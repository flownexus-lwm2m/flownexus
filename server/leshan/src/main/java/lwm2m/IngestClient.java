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
import java.util.Deque;
import java.util.HashMap;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.function.BiConsumer;

import com.fasterxml.jackson.core.JsonProcessingException;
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
 * A request that fails with a connection error or a 5xx status is retried
 * with exponential backoff, ATTEMPTS times in total, and then dropped. A 4xx
 * status is not retried. Retries are kept in memory only, at most
 * MAX_PENDING_RETRIES at a time. Later requests do not wait for a retry, so
 * retries can reorder requests.
 */
public class IngestClient {
    public static final String REGISTRATION = "/flownexus/ingest/registration";
    public static final String TIMESTAMPED = "/flownexus/ingest/resource/timestamped";
    public static final String LESHAN_TOKEN_HEADER = "X-Flownexus-Token";

    static final int ATTEMPTS = 6;
    static final long FIRST_RETRY_MS = 2000;
    static final int MAX_PENDING_RETRIES = 10000;
    static final int DEFAULT_MAX_IN_FLIGHT = 32;
    static final int DEFAULT_MAX_QUEUED_WAITERS = 10000;

    private static final Logger log = LoggerFactory.getLogger(IngestClient.class);
    private static final Duration REQUEST_TIMEOUT = Duration.ofSeconds(10);

    private final String baseUri;
    private final ObjectMapper mapper;
    private final String leshanToken;
    private final long firstRetryMs;
    private final int maxInFlight;
    private final int maxQueuedWaiters;
    private final Object permitLock = new Object();
    private record PermitWaiter(String deviceId, CompletableFuture<Boolean> future) {}

    private int inFlight = 0;
    private int pendingAccepted = 0;
    private final Map<String, Integer> pendingRegistrationsByDevice = new HashMap<>();
    private final Deque<PermitWaiter> priorityWaiters = new ArrayDeque<>();
    private final Deque<PermitWaiter> permitWaiters = new ArrayDeque<>();
    private final AtomicInteger pendingRetries = new AtomicInteger();
    private final Map<String, CompletableFuture<Void>> lastByDevice = new ConcurrentHashMap<>();
    private final HttpClient client = HttpClient.newBuilder()
            .version(HttpClient.Version.HTTP_1_1)
            .connectTimeout(REQUEST_TIMEOUT)
            .build();
    private final ScheduledExecutorService retries = Executors.newSingleThreadScheduledExecutor();

    public IngestClient(String baseUri, ObjectMapper mapper, String leshanToken) {
        this(baseUri, mapper, leshanToken, FIRST_RETRY_MS, resolveMaxInFlight(), DEFAULT_MAX_QUEUED_WAITERS);
    }

    IngestClient(String baseUri, ObjectMapper mapper, String leshanToken, long firstRetryMs) {
        this(baseUri, mapper, leshanToken, firstRetryMs, DEFAULT_MAX_IN_FLIGHT, DEFAULT_MAX_QUEUED_WAITERS);
    }

    IngestClient(String baseUri, ObjectMapper mapper, String leshanToken, long firstRetryMs, int maxInFlight) {
        this(baseUri, mapper, leshanToken, firstRetryMs, maxInFlight, DEFAULT_MAX_QUEUED_WAITERS);
    }

    IngestClient(String baseUri, ObjectMapper mapper, String leshanToken, long firstRetryMs, int maxInFlight,
                 int maxQueuedWaiters) {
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
    }

    private static int resolveMaxInFlight() {
        String raw = System.getenv("INGEST_MAX_CONCURRENCY");
        if (raw == null || raw.isBlank()) {
            return DEFAULT_MAX_IN_FLIGHT;
        }
        try {
            int parsed = Integer.parseInt(raw.trim());
            return Math.max(1, parsed);
        } catch (NumberFormatException e) {
            log.warn("Ignoring invalid INGEST_MAX_CONCURRENCY='{}', using {}", raw, DEFAULT_MAX_IN_FLIGHT);
            return DEFAULT_MAX_IN_FLIGHT;
        }
    }

    private boolean admitRequest(String path, String deviceId) {
        boolean isRegistration = REGISTRATION.equals(path);
        PermitWaiter evicted = null;
        synchronized (permitLock) {
            int maxPending = maxInFlight + maxQueuedWaiters;
            if (pendingAccepted >= maxPending) {
                if (!isRegistration) {
                    return false;
                }
                evicted = permitWaiters.pollFirst();
                if (evicted != null) {
                    pendingAccepted = Math.max(0, pendingAccepted - 1);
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
                    if (deviceId.equals(w.deviceId())) {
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

    private void finishAccepted(String path, String deviceId) {
        boolean isRegistration = REGISTRATION.equals(path);
        synchronized (permitLock) {
            pendingAccepted = Math.max(0, pendingAccepted - 1);
            if (isRegistration && deviceId != null) {
                pendingRegistrationsByDevice.computeIfPresent(deviceId, (k, v) -> v > 1 ? v - 1 : null);
            }
        }
    }

    private CompletableFuture<Boolean> acquirePermit(String path, String deviceId, boolean isRetry) {
        synchronized (permitLock) {
            if (inFlight < maxInFlight) {
                inFlight++;
                return CompletableFuture.completedFuture(true);
            }
            boolean priority = REGISTRATION.equals(path)
                    || (deviceId != null && pendingRegistrationsByDevice.getOrDefault(deviceId, 0) > 0);
            if (isRetry && priorityWaiters.size() + permitWaiters.size() >= maxQueuedWaiters) {
                return CompletableFuture.completedFuture(false);
            }
            CompletableFuture<Boolean> future = new CompletableFuture<>();
            PermitWaiter waiter = new PermitWaiter(deviceId, future);
            if (priority) {
                priorityWaiters.addLast(waiter);
            } else {
                permitWaiters.addLast(waiter);
            }
            return future;
        }
    }

    private void releasePermit() {
        PermitWaiter next = null;
        synchronized (permitLock) {
            next = priorityWaiters.pollFirst();
            if (next == null) {
                next = permitWaiters.pollFirst();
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
        Trace trace = new Trace(RequestId.generate(), deviceId, path);
        String data;
        try {
            data = mapper.writeValueAsString(body);
        } catch (JsonProcessingException e) {
            trace.at(log.atError(), "ingest.serialize_failed").setCause(e)
                    .log("Cannot serialize request to {}", path);
            return;
        }
        HttpRequest request = HttpRequest.newBuilder()
                .uri(URI.create(baseUri + path))
                .timeout(REQUEST_TIMEOUT)
                .header("Content-Type", "application/json")
                .header(RequestId.HEADER, trace.requestId())
                .header(LESHAN_TOKEN_HEADER, leshanToken)
                .POST(HttpRequest.BodyPublishers.ofString(data))
                .build();
        trace.at(log.atDebug(), "ingest.sending").log("POST to {}", request.uri());
        if (!admitRequest(path, deviceId)) {
            trace.at(log.atError(), "ingest.dropped")
                    .addKeyValue("attempt", 1)
                    .log("Dropping request to {}: ingest queue full", request.uri());
            return;
        }
        if (deviceId == null) {
            send(request, trace, 1, onRejected);
            return;
        }
        CompletableFuture<Void> last = lastByDevice.compute(deviceId, (id, previous) ->
                (previous == null ? CompletableFuture.<Void>completedFuture(null) : previous)
                        .thenCompose(done -> send(request, trace, 1, onRejected)));
        last.whenComplete((done, error) -> lastByDevice.remove(deviceId, last));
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
    private CompletableFuture<Void> send(HttpRequest request, Trace trace, int attempt,
                                         BiConsumer<Integer, String> onRejected) {
        boolean isFirstAttempt = attempt == 1;
        return acquirePermit(trace.path(), trace.deviceId(), !isFirstAttempt).thenCompose(acquired -> {
            if (!acquired) {
                trace.at(log.atError(), "ingest.dropped")
                        .addKeyValue("attempt", attempt)
                        .log("Dropping request to {}: evicted from full ingest queue", request.uri());
                return CompletableFuture.completedFuture(null);
            }
            long startNs = System.nanoTime();
            return client.sendAsync(request, HttpResponse.BodyHandlers.ofString())
                    .whenComplete((response, error) -> {
                        if (isFirstAttempt) {
                            finishAccepted(trace.path(), trace.deviceId());
                        }
                        releasePermit();
                        double durationMs = Math.round((System.nanoTime() - startNs) / 10_000.0) / 100.0;
                        Integer statusCode = error == null ? response.statusCode() : null;
                        if (error == null && response.statusCode() < 300) {
                            trace.at(log.atDebug(), "ingest.succeeded")
                                    .addKeyValue("status_code", statusCode)
                                    .addKeyValue("duration_ms", durationMs)
                                    .log("Ingest {} accepted ({})", trace.path(), statusCode);
                            return;
                        }
                        if (error == null && response.statusCode() < 500) {
                            trace.at(log.atWarn(), "ingest.rejected")
                                    .addKeyValue("status_code", statusCode)
                                    .addKeyValue("duration_ms", durationMs)
                                    .log("{} rejected with {}: {}", request.uri(), statusCode, response.body());
                            if (onRejected != null) {
                                onRejected.accept(statusCode, response.body());
                            }
                            return;
                        }
                        String reason = error != null ? error.toString() : "HTTP " + statusCode;
                        if (attempt >= ATTEMPTS) {
                            trace.at(log.atError(), "ingest.dropped")
                                    .addKeyValue("status_code", statusCode)
                                    .addKeyValue("attempt", attempt)
                                    .addKeyValue("duration_ms", durationMs)
                                    .log("Dropping request to {} after {} attempts: {}", request.uri(), attempt,
                                            reason);
                            return;
                        }
                        if (pendingRetries.incrementAndGet() > MAX_PENDING_RETRIES) {
                            pendingRetries.decrementAndGet();
                            trace.at(log.atError(), "ingest.dropped")
                                    .addKeyValue("attempt", attempt)
                                    .log("Dropping request to {}: too many pending retries", request.uri());
                            return;
                        }
                        long delay = firstRetryMs << (attempt - 1);
                        trace.at(log.atWarn(), "ingest.retry_scheduled")
                                .addKeyValue("status_code", statusCode)
                                .addKeyValue("attempt", attempt)
                                .addKeyValue("delay_ms", delay)
                                .addKeyValue("duration_ms", durationMs)
                                .log("Request to {} failed ({}), retry in {} ms", request.uri(), reason, delay);
                        retries.schedule(() -> {
                            pendingRetries.decrementAndGet();
                            send(request, trace, attempt + 1, onRejected);
                        }, delay, TimeUnit.MILLISECONDS);
                    })
                    .handle((response, error) -> null);
        });
    }

    public void stop() {
        retries.shutdownNow();
    }
}
