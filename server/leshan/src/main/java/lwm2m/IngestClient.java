/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m;

import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Deque;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Set;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.Executors;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.function.BiConsumer;
import java.util.function.Function;
import java.util.stream.Collectors;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;

import lwm2m.logging.RequestId;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.slf4j.spi.LoggingEventBuilder;

/**
 * Posts events to the Django ingest API, one request at a time per device.
 *
 * At most INGEST_MAX_CONCURRENCY (default 32) HTTP requests are in flight at
 * once across all devices. At most DEFAULT_MAX_QUEUED_WAITERS (10000) more
 * events may wait, whether buffered, held or queued for a request. When this
 * limit is reached, new telemetry is dropped, and a registration event evicts
 * the oldest waiting telemetry. Registration requests are sent before queued
 * telemetry.
 *
 * postRegistration() and postTelemetry() collect events and post them as one
 * request, separately for registration events and telemetry. A batch is posted
 * when it has INGEST_BATCH_MAX_SIZE (default 50) events, or when its first event
 * is INGEST_BATCH_FLUSH_MS (default 100) old and fewer than
 * INGEST_MAX_CONCURRENCY requests are in flight. Until then it continues to
 * grow. Two smaller registration batches in a row do not go ahead of waiting
 * telemetry. post() skips the delay and always sends a request of its own. An
 * event that Django rejects does not affect the rest of its batch. If Django
 * refuses a whole batch with a 4xx status, its events are posted one by one.
 *
 * Events of a device with an unfinished request, or with buffered events of the
 * other kind, are held back in order and join a later batch. A batch therefore
 * never waits for an earlier request of one of its devices.
 *
 * A request that fails with a connection error or a 5xx status is retried
 * with exponential backoff, ATTEMPTS times in total, and then dropped. A 4xx
 * status is not retried. Retries are kept in memory only, at most
 * MAX_PENDING_RETRIES events at a time. Later requests do not wait for a retry,
 * so retries can reorder requests.
 */
public class IngestClient {
    public static final String REGISTRATION = "/flownexus/ingest/registration";
    public static final String TIMESTAMPED = "/flownexus/ingest/resource/timestamped";
    static final String BATCH_SUFFIX = "/batch";
    public static final String REGISTRATION_BATCH = REGISTRATION + BATCH_SUFFIX;
    public static final String TIMESTAMPED_BATCH = TIMESTAMPED + BATCH_SUFFIX;
    public static final String LESHAN_TOKEN_HEADER = "X-Flownexus-Token";

    static final int ATTEMPTS = 6;
    static final long FIRST_RETRY_MS = 2000;
    static final int MAX_PENDING_RETRIES = 10000;
    static final int DEFAULT_MAX_IN_FLIGHT = 32;
    static final int DEFAULT_MAX_QUEUED_WAITERS = 10000;
    static final int DEFAULT_BATCH_MAX_SIZE = 50;
    /** Django accepts at most this many items per batch. */
    static final int BATCH_SIZE_LIMIT = 500;
    static final int DEFAULT_BATCH_FLUSH_MS = 100;
    static final int BATCH_FLUSH_MS_LIMIT = 10_000;
    static final long STOP_TIMEOUT_MS = 4000;

    private static final Logger log = LoggerFactory.getLogger(IngestClient.class);
    private static final Duration REQUEST_TIMEOUT = Duration.ofSeconds(10);

    private final String baseUri;
    private final ObjectMapper mapper;
    private final String leshanToken;
    private final long firstRetryMs;
    private final int maxInFlight;
    private final int maxQueuedWaiters;
    /** Guards all mutable state below; requests, futures and callbacks run after releasing it. */
    private final Object lock = new Object();

    /** weight: the events it holds of pendingAccepted, 0 for a retry. */
    private record PermitWaiter(Call call, int weight, CompletableFuture<Boolean> future) {}

    private int inFlight = 0;
    private int pendingAccepted = 0;
    private int waitingEvents = 0;
    private final Map<String, Integer> pendingRegistrationsByDevice = new HashMap<>();
    private final Deque<PermitWaiter> priorityWaiters = new ArrayDeque<>();
    private final Map<Call, PermitWaiter> telemetryWaiters = new LinkedHashMap<>();
    /** The entries of telemetryWaiters that are not retries. */
    private final Map<Call, PermitWaiter> evictableWaiters = new LinkedHashMap<>();
    private boolean lastBatchWasRegistrations = false;
    /** The last telemetry request was a due batch that went ahead of telemetryWaiters. */
    private boolean lastTelemetryPassedQueue = false;
    private final AtomicInteger pendingRetries = new AtomicInteger();
    private final int batchMaxSize;
    private final long batchFlushMs;
    private final Buffer registrations = new Buffer();
    private final Buffer telemetry = new Buffer();
    /** Devices with buffered or held events or an unfinished request. */
    private final Map<String, Device> devices = new HashMap<>();
    /** Buffered and held telemetry by sequence number, oldest first. */
    private final Map<Long, Event> waitingTelemetry = new LinkedHashMap<>();
    private long nextSequence = 0;
    private int unfinishedCalls = 0;
    private boolean stopped = false;
    private final HttpClient client = HttpClient.newBuilder()
            .version(HttpClient.Version.HTTP_1_1)
            .connectTimeout(REQUEST_TIMEOUT)
            .build();
    private final ScheduledExecutorService retries = Executors.newSingleThreadScheduledExecutor();

    public IngestClient(String baseUri, ObjectMapper mapper, String leshanToken) {
        this(baseUri, mapper, leshanToken, FIRST_RETRY_MS,
                intFromEnv("INGEST_MAX_CONCURRENCY", DEFAULT_MAX_IN_FLIGHT, 1, Integer.MAX_VALUE),
                DEFAULT_MAX_QUEUED_WAITERS,
                intFromEnv("INGEST_BATCH_MAX_SIZE", DEFAULT_BATCH_MAX_SIZE, 1, BATCH_SIZE_LIMIT),
                intFromEnv("INGEST_BATCH_FLUSH_MS", DEFAULT_BATCH_FLUSH_MS, 1, BATCH_FLUSH_MS_LIMIT));
    }

    IngestClient(String baseUri, ObjectMapper mapper, String leshanToken, long firstRetryMs) {
        this(baseUri, mapper, leshanToken, firstRetryMs, DEFAULT_MAX_IN_FLIGHT, DEFAULT_MAX_QUEUED_WAITERS);
    }

    IngestClient(String baseUri, ObjectMapper mapper, String leshanToken, long firstRetryMs, int maxInFlight) {
        this(baseUri, mapper, leshanToken, firstRetryMs, maxInFlight, DEFAULT_MAX_QUEUED_WAITERS);
    }

    IngestClient(String baseUri, ObjectMapper mapper, String leshanToken, long firstRetryMs, int maxInFlight,
                 int maxQueuedWaiters) {
        this(baseUri, mapper, leshanToken, firstRetryMs, maxInFlight, maxQueuedWaiters, 1, DEFAULT_BATCH_FLUSH_MS);
    }

    /** A batchMaxSize of 1 disables batching. */
    IngestClient(String baseUri, ObjectMapper mapper, String leshanToken, long firstRetryMs, int maxInFlight,
                 int maxQueuedWaiters, int batchMaxSize, long batchFlushMs) {
        if (leshanToken == null || leshanToken.isBlank()) {
            throw new IllegalArgumentException("leshanToken must not be blank");
        }
        if (maxInFlight < 1) {
            throw new IllegalArgumentException("maxInFlight must be >= 1");
        }
        if (maxQueuedWaiters < 0) {
            throw new IllegalArgumentException("maxQueuedWaiters must be >= 0");
        }
        this.baseUri = baseUri;
        this.mapper = mapper;
        this.leshanToken = leshanToken.trim();
        this.firstRetryMs = firstRetryMs;
        this.maxInFlight = maxInFlight;
        this.maxQueuedWaiters = maxQueuedWaiters;
        this.batchMaxSize = Math.max(1, batchMaxSize);
        this.batchFlushMs = batchFlushMs;
    }

    private static int intFromEnv(String name, int fallback, int min, int max) {
        return parseInt(name, System.getenv(name), fallback, min, max);
    }

    static int parseInt(String name, String raw, int fallback, int min, int max) {
        if (raw == null || raw.isBlank()) {
            return fallback;
        }
        try {
            return Math.clamp(Long.parseLong(raw.trim()), min, max);
        } catch (NumberFormatException e) {
            log.warn("Ignoring invalid {}='{}', using {}", name, raw, fallback);
            return fallback;
        }
    }

    /** One accepted event and its serialized body; urgent: it skips the batch delay. */
    private record Event(long sequence, String path, String json, String deviceId,
                         BiConsumer<Integer, String> onRejected, boolean urgent) {
        boolean isRegistration() {
            return REGISTRATION.equals(path);
        }
    }

    /** Events of one kind that wait for a shared request. */
    private static final class Buffer {
        private List<Event> events = new ArrayList<>();
        private ScheduledFuture<?> flushTask;
        /** The batch delay is over, but all permits are taken. */
        private boolean due = false;
        /** A registration event is held behind one of these events. */
        private boolean blocksRegistration = false;

        private void reset() {
            if (flushTask != null) {
                flushTask.cancel(false);
                flushTask = null;
            }
            due = false;
            blocksRegistration = false;
        }

        private List<Event> take() {
            reset();
            List<Event> taken = events;
            events = new ArrayList<>();
            return taken;
        }
    }

    private static final class Device {
        /** The unfinished request, or null. */
        private Call call;
        /** The last request of this device that had to wait for a permit. */
        private Call waiting;
        /** Holds the buffered events of this device if buffered is above 0. */
        private Buffer buffer;
        private int buffered = 0;
        private final Deque<Event> held = new ArrayDeque<>();
        private int heldUrgent = 0;

        private void hold(Event event) {
            held.addLast(event);
            heldUrgent += event.urgent() ? 1 : 0;
        }

        private Event pollHeld() {
            Event event = held.pollFirst();
            heldUrgent -= event.urgent() ? 1 : 0;
            return event;
        }
    }

    /** One HTTP request for one event or a batch; admitted: its events count in pendingAccepted. */
    private record Call(HttpRequest request, Trace trace, List<Event> events, boolean admitted) {
        boolean isBatch() {
            return events.size() > 1;
        }

        boolean isRegistration() {
            return events.get(0).isRegistration();
        }

        Set<String> devices() {
            return events.stream().map(Event::deviceId).filter(Objects::nonNull).collect(Collectors.toSet());
        }

        @Override
        public boolean equals(Object other) {
            return this == other;
        }

        @Override
        public int hashCode() {
            return System.identityHashCode(this);
        }
    }

    /** Counts a new event, or returns false if the queue is full; call with lock held. */
    private boolean admit(boolean isRegistration, String deviceId, List<Runnable> actions) {
        if (pendingAccepted >= maxInFlight + maxQueuedWaiters) {
            if (!isRegistration) {
                return false;
            }
            evictOldestTelemetry(actions);
        }
        pendingAccepted++;
        if (isRegistration && deviceId != null) {
            pendingRegistrationsByDevice.merge(deviceId, 1, Integer::sum);
            // Promote already-queued telemetry of this device so the registration
            // does not stall behind other devices' telemetry.
            Device device = devices.get(deviceId);
            PermitWaiter waiter = device == null ? null : removeTelemetryWaiter(device.waiting);
            if (waiter != null) {
                priorityWaiters.addLast(waiter);
            }
        }
        return true;
    }

    /** Call with lock held. */
    private PermitWaiter removeTelemetryWaiter(Call call) {
        evictableWaiters.remove(call);
        return telemetryWaiters.remove(call);
    }

    /** Call with lock held. */
    private void evictOldestTelemetry(List<Runnable> actions) {
        PermitWaiter waiter = evictableWaiters.isEmpty() ? null : evictableWaiters.values().iterator().next();
        Event event = waitingTelemetry.isEmpty() ? null : waitingTelemetry.values().iterator().next();
        if (event != null && (waiter == null || event.sequence() < waiter.call().events().get(0).sequence())) {
            evictWaiting(event, actions);
        } else if (waiter != null) {
            removeTelemetryWaiter(waiter.call());
            waitingEvents -= waiter.call().events().size();
            pendingAccepted -= waiter.weight();
            actions.add(() -> waiter.future().complete(false));
        }
    }

    /** Call with lock held. */
    private void evictWaiting(Event event, List<Runnable> actions) {
        waitingTelemetry.remove(event.sequence());
        pendingAccepted--;
        Device device = event.deviceId() == null ? null : devices.get(event.deviceId());
        if (telemetry.events.remove(event)) {
            if (telemetry.events.isEmpty()) {
                telemetry.reset();
            }
            if (device != null) {
                device.buffered--;
            }
        } else if (device != null && device.held.remove(event)) {
            device.heldUrgent -= event.urgent() ? 1 : 0;
        }
        if (device != null) {
            advance(event.deviceId(), device, actions);
        }
        actions.add(() -> new Trace(null, event.deviceId(), event.path()).at(log.atError(), "ingest.dropped")
                .addKeyValue("attempt", 1)
                .log("Dropping request to {}: evicted from full ingest queue", event.path()));
    }

    private void finishAccepted(Call call) {
        synchronized (lock) {
            pendingAccepted -= call.events().size();
            for (Event event : call.events()) {
                if (event.isRegistration() && event.deviceId() != null) {
                    pendingRegistrationsByDevice.computeIfPresent(event.deviceId(), (k, v) -> v > 1 ? v - 1 : null);
                }
            }
        }
    }

    private CompletableFuture<Boolean> acquirePermit(Call call, boolean isFirstAttempt) {
        synchronized (lock) {
            if (inFlight < maxInFlight) {
                inFlight++;
                return CompletableFuture.completedFuture(true);
            }
            int size = call.events().size();
            if (!isFirstAttempt && waitingEvents + size > maxQueuedWaiters) {
                return CompletableFuture.completedFuture(false);
            }
            boolean priority = call.isRegistration() || (!pendingRegistrationsByDevice.isEmpty()
                    && call.devices().stream().anyMatch(pendingRegistrationsByDevice::containsKey));
            CompletableFuture<Boolean> future = new CompletableFuture<>();
            PermitWaiter waiter = new PermitWaiter(call, isFirstAttempt ? size : 0, future);
            if (priority) {
                priorityWaiters.addLast(waiter);
            } else {
                telemetryWaiters.put(call, waiter);
                if (isFirstAttempt) {
                    evictableWaiters.put(call, waiter);
                    call.devices().forEach(deviceId -> devices.get(deviceId).waiting = call);
                }
            }
            waitingEvents += size;
            return future;
        }
    }

    private void releasePermit() {
        List<Runnable> actions = new ArrayList<>();
        synchronized (lock) {
            passPermitOn(actions);
        }
        actions.forEach(Runnable::run);
    }

    /** Gives the permit to the next request, or frees it; call with lock held. */
    private void passPermitOn(List<Runnable> actions) {
        PermitWaiter waiter = priorityWaiters.pollFirst();
        if (waiter == null) {
            boolean telemetryWaits = telemetry.due || !telemetryWaiters.isEmpty();
            // Small registration batches alternate with telemetry, which they could otherwise starve
            if (registrations.due && !(lastBatchWasRegistrations && telemetryWaits)) {
                lastBatchWasRegistrations = true;
                startCall(registrations.take(), true, actions);
                return;
            }
            lastBatchWasRegistrations = false;
            boolean mayPassQueue = telemetry.blocksRegistration && !lastTelemetryPassedQueue;
            if (telemetry.due && (mayPassQueue || telemetryWaiters.isEmpty())) {
                lastTelemetryPassedQueue = !telemetryWaiters.isEmpty();
                startCall(telemetry.take(), true, actions);
                return;
            }
            if (telemetryWaiters.isEmpty()) {
                inFlight--;
                return;
            }
            lastTelemetryPassedQueue = false;
            waiter = removeTelemetryWaiter(telemetryWaiters.keySet().iterator().next());
        }
        waitingEvents -= waiter.call().events().size();
        CompletableFuture<Boolean> future = waiter.future();
        actions.add(() -> future.complete(true));
    }

    public void post(String path, Object body) {
        post(path, body, null);
    }

    public void post(String path, Object body, String deviceId) {
        post(path, body, deviceId, null);
    }

    /** Like post; onRejected receives status and body of a 4xx answer, which is not retried. */
    public void post(String path, Object body, String deviceId, BiConsumer<Integer, String> onRejected) {
        accept(path, body, deviceId, onRejected, true);
    }

    /** Like post to REGISTRATION, but may wait to share a request with other events. */
    public void postRegistration(Object body, String deviceId, BiConsumer<Integer, String> onRejected) {
        accept(REGISTRATION, body, deviceId, onRejected, batchMaxSize == 1);
    }

    /** Like post to TIMESTAMPED, but may wait to share a request with other events. */
    public void postTelemetry(Object body, String deviceId, BiConsumer<Integer, String> onRejected) {
        accept(TIMESTAMPED, body, deviceId, onRejected, batchMaxSize == 1);
    }

    private void accept(String path, Object body, String deviceId, BiConsumer<Integer, String> onRejected,
                        boolean urgent) {
        String json;
        try {
            json = mapper.writeValueAsString(body);
        } catch (JsonProcessingException e) {
            new Trace(null, deviceId, path).at(log.atError(), "ingest.serialize_failed").setCause(e)
                    .log("Cannot serialize request to {}", path);
            return;
        }
        List<Runnable> actions = new ArrayList<>();
        boolean admitted;
        synchronized (lock) {
            admitted = admit(REGISTRATION.equals(path), deviceId, actions);
            if (admitted) {
                place(new Event(nextSequence++, path, json, deviceId, onRejected, urgent), actions);
            }
        }
        if (!admitted) {
            new Trace(null, deviceId, path).at(log.atError(), "ingest.dropped")
                    .addKeyValue("attempt", 1)
                    .log("Dropping request to {}: ingest queue full", path);
        }
        actions.forEach(Runnable::run);
    }

    /** Call with lock held and run the actions after releasing it. */
    private void place(Event event, List<Runnable> actions) {
        if (event.deviceId() == null) {
            if (event.urgent()) {
                startCall(List.of(event), false, actions);
            } else {
                addToBuffer(event, actions);
            }
        } else {
            Device device = devices.computeIfAbsent(event.deviceId(), id -> new Device());
            device.hold(event);
            if (!event.isRegistration()) {
                waitingTelemetry.put(event.sequence(), event);
            }
            advance(event.deviceId(), device, actions);
        }
        drainIfStopped(actions);
    }

    /** Moves held events on as far as their order allows; call with lock held. */
    private void advance(String deviceId, Device device, List<Runnable> actions) {
        while (device.call == null && !device.held.isEmpty()) {
            if (device.heldUrgent > 0) {
                if (device.buffered > 0) {
                    drain(device.buffer, actions);
                } else {
                    startCall(pollHeldBatch(device), false, actions);
                }
                continue;
            }
            Buffer target = bufferFor(device.held.peekFirst());
            if (device.buffered > 0 && device.buffer != target) {
                device.buffer.blocksRegistration |= target == registrations;
                return;
            }
            device.buffer = target;
            device.buffered++;
            addToBuffer(device.pollHeld(), actions);
        }
        if (device.call == null && device.buffered == 0) {
            devices.remove(deviceId);
        }
    }

    /** Polls an urgent event alone, or the events of one kind before it. */
    private List<Event> pollHeldBatch(Device device) {
        Event first = device.pollHeld();
        List<Event> events = new ArrayList<>(List.of(first));
        while (!first.urgent() && events.size() < batchMaxSize && !device.held.isEmpty()
                && !device.held.peekFirst().urgent() && first.path().equals(device.held.peekFirst().path())) {
            events.add(device.pollHeld());
        }
        return events;
    }

    private Buffer bufferFor(Event event) {
        return event.isRegistration() ? registrations : telemetry;
    }

    /** Call with lock held. */
    private void addToBuffer(Event event, List<Runnable> actions) {
        Buffer buffer = bufferFor(event);
        buffer.events.add(event);
        if (!event.isRegistration()) {
            waitingTelemetry.putIfAbsent(event.sequence(), event);
        }
        if (buffer.events.size() >= batchMaxSize) {
            drain(buffer, actions);
        } else if (buffer.flushTask == null && !buffer.due && !stopped) {
            buffer.flushTask = retries.schedule(() -> flush(buffer), batchFlushMs, TimeUnit.MILLISECONDS);
        }
    }

    private void flush(Buffer buffer) {
        List<Runnable> actions = new ArrayList<>();
        synchronized (lock) {
            buffer.flushTask = null;
            if (buffer.events.isEmpty()) {
                return;
            }
            if (inFlight < maxInFlight) {
                inFlight++;
                startCall(buffer.take(), true, actions);
            } else {
                buffer.due = true;
            }
        }
        actions.forEach(Runnable::run);
    }

    /** Call with lock held. */
    private void drain(Buffer buffer, List<Runnable> actions) {
        if (!buffer.events.isEmpty()) {
            startCall(buffer.take(), false, actions);
        }
    }

    /** Call with lock held. */
    private void drainIfStopped(List<Runnable> actions) {
        if (stopped) {
            drain(registrations, actions);
            drain(telemetry, actions);
        }
    }

    /** Marks the devices of the events as busy; call with lock held. */
    private void startCall(List<Event> events, boolean hasPermit, List<Runnable> actions) {
        Call call = events.size() == 1 ? singleCall(events.get(0), true) : batchCall(events);
        for (Event event : events) {
            waitingTelemetry.remove(event.sequence());
            if (event.deviceId() != null) {
                Device device = devices.get(event.deviceId());
                device.call = call;
                device.buffered = 0;
            }
        }
        unfinishedCalls++;
        actions.add(() -> (hasPermit ? transmit(call, 1) : send(call, 1))
                .whenComplete((sent, error) -> finish(call)));
    }

    private void finish(Call call) {
        List<Runnable> actions = new ArrayList<>();
        synchronized (lock) {
            call.devices().forEach(deviceId -> finishDevice(call, deviceId, actions));
            drainIfStopped(actions);
            unfinishedCalls--;
            lock.notifyAll();
        }
        actions.forEach(Runnable::run);
    }

    /** Does nothing if the call no longer occupies the device; call with lock held. */
    private void finishDevice(Call call, String deviceId, List<Runnable> actions) {
        Device device = devices.get(deviceId);
        if (device != null && device.call == call) {
            device.call = null;
            advance(deviceId, device, actions);
        }
    }

    private Call singleCall(Event event, boolean admitted) {
        return call(event.path(), event.json(), event.deviceId(), List.of(event), admitted);
    }

    private Call batchCall(List<Event> events) {
        String json = events.stream().map(Event::json).collect(Collectors.joining(",", "{\"items\":[", "]}"));
        return call(events.get(0).path() + BATCH_SUFFIX, json, null, Collections.unmodifiableList(events), true);
    }

    private Call call(String path, String json, String deviceId, List<Event> events, boolean admitted) {
        Trace trace = new Trace(RequestId.generate(), deviceId, path);
        HttpRequest request = HttpRequest.newBuilder()
                .uri(URI.create(baseUri + path))
                .timeout(REQUEST_TIMEOUT)
                .header("Content-Type", "application/json")
                .header(RequestId.HEADER, trace.requestId())
                .header(LESHAN_TOKEN_HEADER, leshanToken)
                .POST(HttpRequest.BodyPublishers.ofString(json))
                .build();
        trace.at(log.atDebug(), "ingest.sending")
                .addKeyValue("batch_size", events.size())
                .log("POST to {}", request.uri());
        return new Call(request, trace, events, admitted);
    }

    /** Correlation fields shared by every log line of one ingest request, across retries. */
    private record Trace(String requestId, String deviceId, String path) {
        LoggingEventBuilder at(LoggingEventBuilder builder, String event) {
            return builder.addKeyValue("event", event)
                    .addKeyValue("request_id", requestId)
                    .addKeyValue("device_id", deviceId)
                    .addKeyValue("path", path);
        }
    }

    /** Completes after this attempt, whether it succeeded or not. */
    private CompletableFuture<Void> send(Call call, int attempt) {
        return acquirePermit(call, isAdmitted(call, attempt)).thenCompose(acquired -> {
            if (!acquired) {
                logDropped(call, attempt, "evicted from full ingest queue");
                return CompletableFuture.<Void>completedFuture(null);
            }
            return transmit(call, attempt);
        });
    }

    private static boolean isAdmitted(Call call, int attempt) {
        return attempt == 1 && call.admitted();
    }

    /** Like send, for a caller that holds a permit. */
    private CompletableFuture<Void> transmit(Call call, int attempt) {
        long startNs = System.nanoTime();
        return client.sendAsync(call.request(), HttpResponse.BodyHandlers.ofString())
                .handle((response, error) -> {
                    // The events of a refused batch stay admitted until they are posted one by one
                    if (isAdmitted(call, attempt) && !isRefusedBatch(call, response)) {
                        finishAccepted(call);
                    }
                    releasePermit();
                    double durationMs = Math.round((System.nanoTime() - startNs) / 10_000.0) / 100.0;
                    return settle(call, attempt, response, error, durationMs);
                })
                .thenCompose(Function.identity())
                .exceptionally(error -> {
                    call.trace().at(log.atError(), "ingest.failed").setCause(error)
                            .log("Handling the answer to {} failed", call.request().uri());
                    return null;
                });
    }

    private static boolean isRefusedBatch(Call call, HttpResponse<String> response) {
        return call.isBatch() && response != null && response.statusCode() >= 300 && response.statusCode() < 500;
    }

    private CompletableFuture<Void> settle(Call call, int attempt, HttpResponse<String> response, Throwable error,
                                           double durationMs) {
        CompletableFuture<Void> settled = CompletableFuture.completedFuture(null);
        Trace trace = call.trace();
        URI uri = call.request().uri();
        if (error != null) {
            retry(call, attempt, null, error.toString(), durationMs);
            return settled;
        }
        int statusCode = response.statusCode();
        if (statusCode >= 500) {
            retry(call, attempt, statusCode, "HTTP " + statusCode, durationMs);
            return settled;
        }
        if (statusCode < 300) {
            trace.at(log.atDebug(), "ingest.succeeded")
                    .addKeyValue("status_code", statusCode)
                    .addKeyValue("duration_ms", durationMs)
                    .log("Ingest {} accepted ({})", trace.path(), statusCode);
            if (call.isBatch()) {
                handleRejectedItems(call, attempt, response.body(), durationMs);
            }
            return settled;
        }
        trace.at(log.atWarn(), "ingest.rejected")
                .addKeyValue("status_code", statusCode)
                .addKeyValue("duration_ms", durationMs)
                .log("{} rejected with {}: {}", uri, statusCode, response.body());
        if (call.isBatch()) {
            return sendOneByOne(call, isAdmitted(call, attempt));
        }
        notifyRejected(call.events().get(0), statusCode, response.body());
        return settled;
    }

    private static void notifyRejected(Event event, int statusCode, String body) {
        if (event.onRejected() == null) {
            return;
        }
        try {
            event.onRejected().accept(statusCode, body);
        } catch (RuntimeException e) {
            new Trace(null, event.deviceId(), event.path()).at(log.atError(), "ingest.failed").setCause(e)
                    .log("Handling the rejection of a request to {} failed", event.path());
        }
    }

    /** Handles each rejected item like the answer to a request of its own. */
    private void handleRejectedItems(Call call, int attempt, String body, double durationMs) {
        JsonNode answer;
        try {
            answer = mapper.readTree(body);
        } catch (JsonProcessingException e) {
            call.trace().at(log.atError(), "ingest.invalid_answer").setCause(e)
                    .log("Cannot read the answer to {}", call.request().uri());
            return;
        }
        for (JsonNode item : answer.path("rejected")) {
            int index = item.path("index").asInt(-1);
            if (index < 0 || index >= call.events().size()) {
                call.trace().at(log.atError(), "ingest.invalid_answer")
                        .log("{} rejected an unknown item {}", call.request().uri(), index);
                continue;
            }
            Event event = call.events().get(index);
            int statusCode = item.path("status").asInt();
            if (statusCode >= 500) {
                retry(singleCall(event, false), attempt, statusCode, "HTTP " + statusCode, durationMs);
                continue;
            }
            new Trace(call.trace().requestId(), event.deviceId(), event.path()).at(log.atWarn(), "ingest.rejected")
                    .addKeyValue("status_code", statusCode)
                    .log("{} rejected an item with {}: {}", call.request().uri(), statusCode, item);
            notifyRejected(event, statusCode, item.toString());
        }
    }

    /** Fallback for a batch refused as a whole, for example by an older Django without the batch route. */
    private CompletableFuture<Void> sendOneByOne(Call batch, boolean admitted) {
        Map<String, CompletableFuture<Void>> last = new HashMap<>();
        for (Event event : batch.events()) {
            Call call = singleCall(event, admitted);
            last.compute(event.deviceId(), (deviceId, previous) ->
                    previous == null ? send(call, 1) : previous.thenCompose(done -> send(call, 1)));
        }
        last.replaceAll((deviceId, sent) -> sent.whenComplete((done, error) -> {
            List<Runnable> actions = new ArrayList<>();
            synchronized (lock) {
                finishDevice(batch, deviceId, actions);
                drainIfStopped(actions);
            }
            actions.forEach(Runnable::run);
        }));
        return CompletableFuture.allOf(last.values().toArray(CompletableFuture[]::new));
    }

    private void retry(Call call, int attempt, Integer statusCode, String reason, double durationMs) {
        if (attempt >= ATTEMPTS) {
            logDropped(call, attempt, "failed after " + attempt + " attempts: " + reason);
            return;
        }
        int size = call.events().size();
        if (pendingRetries.addAndGet(size) > MAX_PENDING_RETRIES) {
            pendingRetries.addAndGet(-size);
            logDropped(call, attempt, "too many pending retries");
            return;
        }
        long delay = firstRetryMs << (attempt - 1);
        try {
            retries.schedule(() -> {
                pendingRetries.addAndGet(-size);
                send(call, attempt + 1);
            }, delay, TimeUnit.MILLISECONDS);
        } catch (RejectedExecutionException e) {
            pendingRetries.addAndGet(-size);
            logDropped(call, attempt, "stopping, last failure: " + reason);
            return;
        }
        call.trace().at(log.atWarn(), "ingest.retry_scheduled")
                .addKeyValue("status_code", statusCode)
                .addKeyValue("attempt", attempt)
                .addKeyValue("delay_ms", delay)
                .addKeyValue("duration_ms", durationMs)
                .addKeyValue("batch_size", size)
                .log("Request to {} failed ({}), retry in {} ms", call.request().uri(), reason, delay);
    }

    private static void logDropped(Call call, int attempt, String reason) {
        call.trace().at(log.atError(), "ingest.dropped")
                .addKeyValue("attempt", attempt)
                .addKeyValue("batch_size", call.events().size())
                .log("Dropping request to {} of {}: {}", call.request().uri(), call.devices(), reason);
    }

    /** Whether no event waits and no request is unfinished, except for retries. */
    boolean isIdle() {
        synchronized (lock) {
            return pendingAccepted == 0 && waitingEvents == 0 && inFlight == 0 && unfinishedCalls == 0
                    && devices.isEmpty() && pendingRegistrationsByDevice.isEmpty() && waitingTelemetry.isEmpty()
                    && registrations.events.isEmpty() && telemetry.events.isEmpty()
                    && telemetryWaiters.isEmpty() && evictableWaiters.isEmpty();
        }
    }

    /** Sends buffered and held events and waits up to STOP_TIMEOUT_MS for them; drops pending retries. */
    public void stop() {
        List<Runnable> actions = new ArrayList<>();
        synchronized (lock) {
            stopped = true;
            drainIfStopped(actions);
        }
        actions.forEach(Runnable::run);
        int unanswered = awaitCalls();
        if (unanswered > 0) {
            log.atError().addKeyValue("event", "ingest.dropped")
                    .log("Stopping with {} unanswered ingest events", unanswered);
        }
        retries.shutdownNow();
        int lost = pendingRetries.get();
        if (lost > 0) {
            log.atError().addKeyValue("event", "ingest.dropped").log("Dropping {} pending retries on stop", lost);
        }
    }

    /** Returns the number of events without an answer after STOP_TIMEOUT_MS. */
    private int awaitCalls() {
        long deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(STOP_TIMEOUT_MS);
        synchronized (lock) {
            try {
                long left = STOP_TIMEOUT_MS;
                while (unfinishedCalls > 0 && left > 0) {
                    lock.wait(left);
                    left = TimeUnit.NANOSECONDS.toMillis(deadline - System.nanoTime());
                }
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }
            return pendingAccepted;
        }
    }
}
