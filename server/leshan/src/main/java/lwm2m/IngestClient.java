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
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Set;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Executors;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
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
 * once across all devices; additional requests (including per-device chains)
 * are bounded by DEFAULT_MAX_QUEUED_WAITERS (10000). REGISTRATION events take
 * priority over telemetry and can evict the oldest queued telemetry when full.
 *
 * postTelemetry() collects events for INGEST_BATCH_FLUSH_MS (default 100) or up
 * to INGEST_BATCH_MAX_SIZE (default 50) events and posts them as one request. A
 * later event of the same device waits for that request. An event that Django
 * rejects does not affect the rest of its batch.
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
    public static final String TIMESTAMPED_BATCH = TIMESTAMPED + "/batch";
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
    private final Object permitLock = new Object();

    /** weight: the events it holds of pendingAccepted, 0 for a retry. */
    private record PermitWaiter(Call call, int weight, CompletableFuture<Boolean> future) {}

    private int inFlight = 0;
    private int pendingAccepted = 0;
    private int waitingEvents = 0;
    private final Map<String, Integer> pendingRegistrationsByDevice = new HashMap<>();
    private final Deque<PermitWaiter> priorityWaiters = new ArrayDeque<>();
    private final Deque<PermitWaiter> permitWaiters = new ArrayDeque<>();
    private final AtomicInteger pendingRetries = new AtomicInteger();
    private final Map<String, CompletableFuture<Void>> lastByDevice = new ConcurrentHashMap<>();
    private final int batchMaxSize;
    private final long batchFlushMs;
    /** Guards the batch buffer and the order in which calls enter lastByDevice. */
    private final Object orderLock = new Object();
    private List<Event> buffer = new ArrayList<>();
    private ScheduledFuture<?> flushTask;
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
        this.batchMaxSize = batchMaxSize;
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

    /** One accepted event and its serialized body. */
    private record Event(String path, String json, String deviceId, BiConsumer<Integer, String> onRejected) {}

    /** One HTTP request for one event or a batch; admitted: its events count in pendingAccepted. */
    private record Call(HttpRequest request, Trace trace, List<Event> events, boolean admitted) {
        boolean isBatch() {
            return TIMESTAMPED_BATCH.equals(trace.path());
        }

        boolean isRegistration() {
            return REGISTRATION.equals(trace.path());
        }

        Set<String> devices() {
            return events.stream().map(Event::deviceId).filter(Objects::nonNull).collect(Collectors.toSet());
        }

        boolean concerns(String deviceId) {
            return events.stream().anyMatch(event -> deviceId.equals(event.deviceId()));
        }
    }

    private boolean admitEvent(Event event) {
        boolean isRegistration = REGISTRATION.equals(event.path());
        String deviceId = event.deviceId();
        PermitWaiter evicted = null;
        synchronized (permitLock) {
            int maxPending = maxInFlight + maxQueuedWaiters;
            if (pendingAccepted >= maxPending) {
                if (!isRegistration) {
                    return false;
                }
                evicted = pollWaiter(permitWaiters);
                if (evicted != null) {
                    pendingAccepted = Math.max(0, pendingAccepted - evicted.weight());
                }
            }
            pendingAccepted++;
            if (isRegistration && deviceId != null) {
                pendingRegistrationsByDevice.merge(deviceId, 1, Integer::sum);
                // Promote any already-queued telemetry for this device so the registration
                // does not stall behind other devices' telemetry.
                var it = permitWaiters.iterator();
                while (it.hasNext()) {
                    PermitWaiter w = it.next();
                    if (w.call().concerns(deviceId)) {
                        it.remove();
                        priorityWaiters.addLast(w);
                    }
                }
            }
        }
        if (evicted != null) {
            evicted.future().complete(false);
        }
        return true;
    }

    private void finishAccepted(Call call) {
        synchronized (permitLock) {
            pendingAccepted = Math.max(0, pendingAccepted - call.events().size());
            if (call.isRegistration()) {
                for (String deviceId : call.devices()) {
                    pendingRegistrationsByDevice.computeIfPresent(deviceId, (k, v) -> v > 1 ? v - 1 : null);
                }
            }
        }
    }

    private CompletableFuture<Boolean> acquirePermit(Call call, boolean isFirstAttempt) {
        synchronized (permitLock) {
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
                permitWaiters.addLast(waiter);
            }
            waitingEvents += size;
            return future;
        }
    }

    /** Call with permitLock held. */
    private PermitWaiter pollWaiter(Deque<PermitWaiter> waiters) {
        PermitWaiter waiter = waiters.pollFirst();
        if (waiter != null) {
            waitingEvents -= waiter.call().events().size();
        }
        return waiter;
    }

    private void releasePermit() {
        PermitWaiter next = null;
        synchronized (permitLock) {
            next = pollWaiter(priorityWaiters);
            if (next == null) {
                next = pollWaiter(permitWaiters);
            }
            if (next == null) {
                inFlight = Math.max(0, inFlight - 1);
            }
        }
        if (next != null) {
            next.future().complete(true);
        }
    }

    public void post(String path, Object body) {
        post(path, body, null);
    }

    public void post(String path, Object body, String deviceId) {
        post(path, body, deviceId, null);
    }

    /** Like post; onRejected receives status and body of a 4xx answer, which is not retried. */
    public void post(String path, Object body, String deviceId, BiConsumer<Integer, String> onRejected) {
        Event event = accept(path, body, deviceId, onRejected);
        if (event == null) {
            return;
        }
        Runnable telemetry = null;
        Runnable send;
        synchronized (orderLock) {
            if (deviceId != null && buffer.stream().anyMatch(other -> deviceId.equals(other.deviceId()))) {
                telemetry = drainBuffer();
            }
            send = enqueue(singleCall(event, true));
        }
        if (telemetry != null) {
            telemetry.run();
        }
        send.run();
    }

    /** Like post to TIMESTAMPED, but may wait up to batchFlushMs to share a request with other events. */
    public void postTelemetry(Object body, String deviceId, BiConsumer<Integer, String> onRejected) {
        if (batchMaxSize <= 1) {
            post(TIMESTAMPED, body, deviceId, onRejected);
            return;
        }
        Event event = accept(TIMESTAMPED, body, deviceId, onRejected);
        if (event == null) {
            return;
        }
        Runnable batch = null;
        synchronized (orderLock) {
            buffer.add(event);
            if (buffer.size() >= batchMaxSize || stopped) {
                batch = drainBuffer();
            } else if (flushTask == null) {
                flushTask = retries.schedule(this::flush, batchFlushMs, TimeUnit.MILLISECONDS);
            }
        }
        if (batch != null) {
            batch.run();
        }
    }

    private void flush() {
        Runnable batch;
        synchronized (orderLock) {
            batch = drainBuffer();
        }
        batch.run();
    }

    /** Serialize and admit an event; null if it is dropped. */
    private Event accept(String path, Object body, String deviceId, BiConsumer<Integer, String> onRejected) {
        Event event;
        try {
            event = new Event(path, mapper.writeValueAsString(body), deviceId, onRejected);
        } catch (JsonProcessingException e) {
            new Trace(null, deviceId, path).at(log.atError(), "ingest.serialize_failed").setCause(e)
                    .log("Cannot serialize request to {}", path);
            return null;
        }
        if (!admitEvent(event)) {
            new Trace(null, deviceId, path).at(log.atError(), "ingest.dropped")
                    .addKeyValue("attempt", 1)
                    .log("Dropping request to {}: ingest queue full", path);
            return null;
        }
        return event;
    }

    /** Call with orderLock held and run the result after releasing it. */
    private Runnable drainBuffer() {
        if (flushTask != null) {
            flushTask.cancel(false);
            flushTask = null;
        }
        List<Event> events = buffer;
        if (events.isEmpty()) {
            return () -> { };
        }
        buffer = new ArrayList<>();
        return enqueue(events.size() == 1 ? singleCall(events.get(0), true) : batchCall(events));
    }

    /** Order a call after earlier ones of its devices; call with orderLock held, run after releasing it. */
    private Runnable enqueue(Call call) {
        Set<String> devices = call.devices();
        CompletableFuture<?>[] previous = devices.stream()
                .map(lastByDevice::get).filter(Objects::nonNull).toArray(CompletableFuture[]::new);
        CompletableFuture<Void> done = new CompletableFuture<>();
        devices.forEach(deviceId -> lastByDevice.put(deviceId, done));
        return () -> CompletableFuture.allOf(previous)
                .thenCompose(ready -> send(call, 1))
                .whenComplete((sent, error) -> {
                    devices.forEach(deviceId -> lastByDevice.remove(deviceId, done));
                    done.complete(null);
                });
    }

    private Call singleCall(Event event, boolean admitted) {
        return call(event.path(), event.json(), event.deviceId(), List.of(event), admitted);
    }

    private Call batchCall(List<Event> events) {
        String json = events.stream().map(Event::json).collect(Collectors.joining(",", "{\"items\":[", "]}"));
        return call(TIMESTAMPED_BATCH, json, null, Collections.unmodifiableList(events), true);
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
        boolean isFirstAttempt = attempt == 1 && call.admitted();
        return acquirePermit(call, isFirstAttempt).thenCompose(acquired -> {
            if (!acquired) {
                logDropped(call, attempt, "evicted from full ingest queue");
                return CompletableFuture.<Void>completedFuture(null);
            }
            long startNs = System.nanoTime();
            return client.sendAsync(call.request(), HttpResponse.BodyHandlers.ofString())
                    .handle((response, error) -> {
                        if (isFirstAttempt) {
                            finishAccepted(call);
                        }
                        releasePermit();
                        double durationMs = Math.round((System.nanoTime() - startNs) / 10_000.0) / 100.0;
                        return settle(call, attempt, response, error, durationMs);
                    })
                    .thenCompose(Function.identity());
        }).exceptionally(error -> {
            call.trace().at(log.atError(), "ingest.failed").setCause(error)
                    .log("Handling the answer to {} failed", call.request().uri());
            return null;
        });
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
            return sendOneByOne(call.events());
        }
        BiConsumer<Integer, String> onRejected = call.events().get(0).onRejected();
        if (onRejected != null) {
            onRejected.accept(statusCode, response.body());
        }
        return settled;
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
            if (event.onRejected() != null) {
                event.onRejected().accept(statusCode, item.toString());
            }
        }
    }

    /** Fallback for a batch refused as a whole, for example by an older Django without the batch route. */
    private CompletableFuture<Void> sendOneByOne(List<Event> events) {
        Map<String, CompletableFuture<Void>> last = new HashMap<>();
        for (Event event : events) {
            Call call = singleCall(event, false);
            last.compute(event.deviceId(), (deviceId, previous) ->
                    previous == null ? send(call, 1) : previous.thenCompose(done -> send(call, 1)));
        }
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

    /** Sends buffered telemetry and waits up to STOP_TIMEOUT_MS for queued requests; drops pending retries. */
    public void stop() {
        Runnable batch;
        synchronized (orderLock) {
            stopped = true;
            batch = drainBuffer();
        }
        batch.run();
        try {
            CompletableFuture.allOf(lastByDevice.values().toArray(CompletableFuture[]::new))
                    .get(STOP_TIMEOUT_MS, TimeUnit.MILLISECONDS);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } catch (ExecutionException | TimeoutException e) {
            log.atError().addKeyValue("event", "ingest.dropped")
                    .log("Stopping with unanswered ingest requests of {} devices", lastByDevice.size());
        }
        retries.shutdownNow();
        int lost = pendingRetries.get();
        if (lost > 0) {
            log.atError().addKeyValue("event", "ingest.dropped").log("Dropping {} pending retries on stop", lost);
        }
    }
}
