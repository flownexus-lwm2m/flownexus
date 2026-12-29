/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.io.IOException;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;

import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.HttpServer;

import lwm2m.logging.RequestId;

/** Runs IngestClient against a local HTTP server that answers with a list of status codes. */
class IngestClientTest {
    private static final String HELD = "{\"held\":true}";

    private final CountDownLatch release = new CountDownLatch(1);
    private final ExecutorService executor = Executors.newCachedThreadPool();
    private HttpServer server;
    private IngestClient client;
    private final BlockingQueue<String> bodies = new LinkedBlockingQueue<>();
    private final BlockingQueue<String> paths = new LinkedBlockingQueue<>();
    /** Answer bodies of 2xx responses, in order; empty when used up. */
    private final BlockingQueue<String> answerBodies = new LinkedBlockingQueue<>();
    private final BlockingQueue<String> requestIds = new LinkedBlockingQueue<>();
    private final BlockingQueue<String> tokens = new LinkedBlockingQueue<>();
    private final BlockingQueue<String> upgrades = new LinkedBlockingQueue<>();

    private void start(List<Integer> statuses) throws IOException {
        start(statuses, "test-token");
    }

    private void start(List<Integer> statuses, String leshanToken) throws IOException {
        BlockingQueue<Integer> answers = new LinkedBlockingQueue<>(statuses);
        server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        server.createContext("/", exchange -> {
            String reqId = exchange.getRequestHeaders().getFirst(RequestId.HEADER);
            requestIds.add(reqId == null ? "" : reqId);
            String token = exchange.getRequestHeaders().getFirst(IngestClient.LESHAN_TOKEN_HEADER);
            tokens.add(token == null ? "" : token);
            String upgrade = exchange.getRequestHeaders().getFirst("Upgrade");
            upgrades.add(upgrade == null ? "" : upgrade);
            String body = new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8);
            paths.add(exchange.getRequestURI().getPath());
            bodies.add(body);
            if (HELD.equals(body)) {
                try {
                    release.await(5, TimeUnit.SECONDS);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                }
            }
            Integer status = answers.poll();
            String answer = status == null || status < 300 ? answerBodies.poll() : null;
            if (answer == null) {
                exchange.sendResponseHeaders(status == null ? 201 : status, -1);
            } else {
                byte[] bytes = answer.getBytes(StandardCharsets.UTF_8);
                exchange.sendResponseHeaders(200, bytes.length);
                exchange.getResponseBody().write(bytes);
            }
            exchange.close();
        });
        server.setExecutor(executor);
        server.start();
        client = new IngestClient(
                "http://127.0.0.1:" + server.getAddress().getPort(), new ObjectMapper(), leshanToken, 10);
    }

    @AfterEach
    void stop() {
        if (client != null) {
            client.stop();
        }
        if (server != null) {
            server.stop(0);
        }
        executor.shutdownNow();
    }

    private List<String> received(int count) throws InterruptedException {
        List<String> received = new java.util.ArrayList<>();
        for (int i = 0; i < count; i++) {
            String body = bodies.poll(5, TimeUnit.SECONDS);
            if (body == null) {
                break;
            }
            received.add(body);
        }
        // Nothing else may arrive after the expected requests
        String extra = bodies.poll(300, TimeUnit.MILLISECONDS);
        if (extra != null) {
            received.add(extra);
        }
        return received;
    }

    @Test
    void retriesServerErrorsUntilAccepted() throws Exception {
        start(List.of(503, 500));
        client.post(IngestClient.REGISTRATION, Map.of("ep", "a"));

        assertEquals(List.of("{\"ep\":\"a\"}", "{\"ep\":\"a\"}", "{\"ep\":\"a\"}"), received(3));
    }

    @Test
    void sendsOneRequestAtATimePerDevice() throws Exception {
        start(List.of());
        client.post(IngestClient.TIMESTAMPED, Map.of("held", true), "dev-1");
        client.post(IngestClient.TIMESTAMPED, Map.of("n", 2), "dev-1");
        client.post(IngestClient.TIMESTAMPED, Map.of("n", 3), "dev-1");
        client.post(IngestClient.TIMESTAMPED, Map.of("n", 1), "dev-2");

        assertEquals(Set.of(HELD, "{\"n\":1}"), Set.copyOf(received(2)));
        release.countDown();
        assertEquals(List.of("{\"n\":2}", "{\"n\":3}"), received(2));
    }

    @Test
    void doesNotRetryClientErrors() throws Exception {
        start(List.of(400));
        client.post(IngestClient.REGISTRATION, Map.of("ep", "a"));

        assertEquals(1, received(1).size());
    }

    @Test
    void dropsTheRequestAfterAllAttempts() throws Exception {
        start(List.of(503, 503, 503, 503, 503, 503, 503));
        client.post(IngestClient.REGISTRATION, Map.of("ep", "a"));

        assertEquals(IngestClient.ATTEMPTS, received(IngestClient.ATTEMPTS).size());
    }

    @Test
    void sendsConsistentRequestIdAcrossRetriesAndFreshIdsPerPost() throws Exception {
        start(List.of(503, 201, 201));
        client.post(IngestClient.REGISTRATION, Map.of("ep", "dev-1"), "dev-1");
        assertEquals(2, received(2).size());
        String attempt1 = requestIds.poll(1, TimeUnit.SECONDS);
        String attempt2 = requestIds.poll(1, TimeUnit.SECONDS);
        assertNotNull(RequestId.validate(attempt1));
        assertEquals(attempt1, attempt2);

        client.post(IngestClient.REGISTRATION, Map.of("ep", "dev-1"), "dev-1");
        assertEquals(1, received(1).size());
        String secondPost = requestIds.poll(1, TimeUnit.SECONDS);
        assertNotNull(RequestId.validate(secondPost));
        assertNotEquals(attempt1, secondPost);
    }

    @Test
    void sendsLeshanTokenHeaderIncludingRetries() throws Exception {
        start(List.of(503, 201), "secret-leshan-token");
        client.post(IngestClient.REGISTRATION, Map.of("ep", "dev-1"), "dev-1");

        assertEquals(2, received(2).size());
        assertEquals("secret-leshan-token", tokens.poll(1, TimeUnit.SECONDS));
        assertEquals("secret-leshan-token", tokens.poll(1, TimeUnit.SECONDS));
    }

    @Test
    void doesNotSendHttp2UpgradeHeader() throws Exception {
        start(List.of(201));
        client.post(IngestClient.REGISTRATION, Map.of("ep", "dev-1"), "dev-1");

        assertEquals(1, received(1).size());
        assertEquals("", upgrades.poll(1, TimeUnit.SECONDS));
    }

    @Test
    void rejectsBlankLeshanToken() {
        ObjectMapper mapper = new ObjectMapper();
        assertThrows(IllegalArgumentException.class, () -> new IngestClient("http://127.0.0.1:8000", mapper, null));
        assertThrows(IllegalArgumentException.class, () -> new IngestClient("http://127.0.0.1:8000", mapper, "   "));
    }

    @Test
    void capsGlobalInFlightRequests() throws Exception {
        start(List.of());
        client.stop();
        client = new IngestClient(
                "http://127.0.0.1:" + server.getAddress().getPort(), new ObjectMapper(), "test-token", 10, 2);

        client.post(IngestClient.TIMESTAMPED, Map.of("held", true), "dev-1");
        client.post(IngestClient.TIMESTAMPED, Map.of("held", true), "dev-2");
        client.post(IngestClient.TIMESTAMPED, Map.of("n", 3), "dev-3");

        assertNotNull(bodies.poll(5, TimeUnit.SECONDS));
        assertNotNull(bodies.poll(5, TimeUnit.SECONDS));
        // Third device must wait until one of the 2 global in-flight permits is released.
        assertEquals(null, bodies.poll(300, TimeUnit.MILLISECONDS));

        release.countDown();
        assertEquals("{\"n\":3}", bodies.poll(5, TimeUnit.SECONDS));
    }

    @Test
    void prioritizesRegistrationsOverQueuedTelemetry() throws Exception {
        start(List.of());
        client.stop();
        client = new IngestClient(
                "http://127.0.0.1:" + server.getAddress().getPort(), new ObjectMapper(), "test-token", 10, 1);

        client.post(IngestClient.TIMESTAMPED, Map.of("held", true), "dev-1");
        assertNotNull(bodies.poll(5, TimeUnit.SECONDS));

        client.post(IngestClient.TIMESTAMPED, Map.of("kind", "telemetry"), "dev-2");
        client.post(IngestClient.REGISTRATION, Map.of("kind", "registration"), "dev-3");

        release.countDown();
        assertEquals("{\"kind\":\"registration\"}", bodies.poll(5, TimeUnit.SECONDS));
        assertEquals("{\"kind\":\"telemetry\"}", bodies.poll(5, TimeUnit.SECONDS));
    }

    @Test
    void dropsRequestsWhenWaitQueueIsFull() throws Exception {
        start(List.of());
        client.stop();
        client = new IngestClient(
                "http://127.0.0.1:" + server.getAddress().getPort(), new ObjectMapper(), "test-token", 10, 1, 1);

        client.post(IngestClient.TIMESTAMPED, Map.of("held", true), "dev-1");
        assertNotNull(bodies.poll(5, TimeUnit.SECONDS));

        // Second fills the 1-slot wait queue; third must be dropped immediately.
        client.post(IngestClient.TIMESTAMPED, Map.of("n", 2), "dev-2");
        client.post(IngestClient.TIMESTAMPED, Map.of("n", 3), "dev-3");

        release.countDown();
        assertEquals("{\"n\":2}", bodies.poll(5, TimeUnit.SECONDS));
        assertEquals(null, bodies.poll(300, TimeUnit.MILLISECONDS));
    }

    @Test
    void releasesPermitAfterServerError() throws Exception {
        start(List.of(500, 201, 201));
        client.stop();
        client = new IngestClient(
                "http://127.0.0.1:" + server.getAddress().getPort(), new ObjectMapper(), "test-token", 50, 1);

        client.post(IngestClient.TIMESTAMPED, Map.of("n", 1), "dev-1");
        client.post(IngestClient.TIMESTAMPED, Map.of("n", 2), "dev-2");

        // dev-1 fails with 500 and releases the single slot so dev-2 proceeds before dev-1 retries.
        assertEquals("{\"n\":1}", bodies.poll(5, TimeUnit.SECONDS));
        assertEquals("{\"n\":2}", bodies.poll(5, TimeUnit.SECONDS));
        assertEquals("{\"n\":1}", bodies.poll(5, TimeUnit.SECONDS));
    }

    @Test
    void capsTotalQueuedMessagesAcrossPerDeviceChains() throws Exception {
        start(List.of());
        client.stop();
        // 1 in-flight + 1 queued = at most 2 pending messages total, even for one device.
        client = new IngestClient(
                "http://127.0.0.1:" + server.getAddress().getPort(), new ObjectMapper(), "test-token", 10, 1, 1);

        client.post(IngestClient.TIMESTAMPED, Map.of("held", true), "dev-1");
        assertNotNull(bodies.poll(5, TimeUnit.SECONDS));

        client.post(IngestClient.TIMESTAMPED, Map.of("n", 2), "dev-1");
        client.post(IngestClient.TIMESTAMPED, Map.of("n", 3), "dev-1");

        release.countDown();
        assertEquals("{\"n\":2}", bodies.poll(5, TimeUnit.SECONDS));
        assertEquals(null, bodies.poll(300, TimeUnit.MILLISECONDS));
    }

    @Test
    void registrationEvictsOldestTelemetryWhenQueueIsFull() throws Exception {
        start(List.of());
        client.stop();
        client = new IngestClient(
                "http://127.0.0.1:" + server.getAddress().getPort(), new ObjectMapper(), "test-token", 10, 1, 1);

        client.post(IngestClient.TIMESTAMPED, Map.of("held", true), "dev-1");
        assertNotNull(bodies.poll(5, TimeUnit.SECONDS));

        // Fill the 1-slot wait queue with telemetry, then post a registration.
        client.post(IngestClient.TIMESTAMPED, Map.of("kind", "telemetry"), "dev-2");
        client.post(IngestClient.REGISTRATION, Map.of("kind", "registration"), "dev-3");

        release.countDown();
        assertEquals("{\"kind\":\"registration\"}", bodies.poll(5, TimeUnit.SECONDS));
        assertEquals(null, bodies.poll(300, TimeUnit.MILLISECONDS));
    }

    @Test
    void registrationInheritsPriorityForSameDeviceTelemetry() throws Exception {
        start(List.of());
        client.stop();
        client = new IngestClient(
                "http://127.0.0.1:" + server.getAddress().getPort(), new ObjectMapper(), "test-token", 10, 1, 10);

        client.post(IngestClient.TIMESTAMPED, Map.of("held", true), "dev-1");
        assertNotNull(bodies.poll(5, TimeUnit.SECONDS));

        // Queue telemetry for two other devices, then telemetry + registration for dev-prio.
        client.post(IngestClient.TIMESTAMPED, Map.of("dev", "other-1"), "dev-other-1");
        client.post(IngestClient.TIMESTAMPED, Map.of("dev", "other-2"), "dev-other-2");
        client.post(IngestClient.TIMESTAMPED, Map.of("dev", "prio-tel"), "dev-prio");
        client.post(IngestClient.REGISTRATION, Map.of("dev", "prio-reg"), "dev-prio");

        release.countDown();
        // dev-prio's telemetry is promoted ahead of both other devices, and dev-prio's
        // registration runs ahead of remaining queued telemetry.
        assertEquals("{\"dev\":\"prio-tel\"}", bodies.poll(5, TimeUnit.SECONDS));
        List<String> rest = List.of(
                bodies.poll(5, TimeUnit.SECONDS),
                bodies.poll(5, TimeUnit.SECONDS),
                bodies.poll(5, TimeUnit.SECONDS));
        assertEquals("{\"dev\":\"other-2\"}", rest.get(2));
        assertEquals(Set.of("{\"dev\":\"prio-reg\"}", "{\"dev\":\"other-1\"}"), Set.of(rest.get(0), rest.get(1)));
    }

    private void startBatching(List<Integer> statuses, int maxInFlight, int maxSize, long flushMs) throws IOException {
        start(statuses);
        client.stop();
        client = new IngestClient("http://127.0.0.1:" + server.getAddress().getPort(), new ObjectMapper(),
                "test-token", 10, maxInFlight, 10, maxSize, flushMs);
    }

    private void telemetry(int n, String deviceId) {
        client.postTelemetry(Map.of("n", n), deviceId, null);
    }

    @Test
    void sendsAFullBatchWithoutWaitingForTheTimer() throws Exception {
        startBatching(List.of(), 4, 2, 60_000);
        telemetry(1, "dev-1");
        telemetry(2, "dev-2");

        assertEquals(List.of("{\"items\":[{\"n\":1},{\"n\":2}]}"), received(1));
        assertEquals(IngestClient.TIMESTAMPED_BATCH, paths.poll());
    }

    @Test
    void sendsAPartialBatchAfterTheFlushInterval() throws Exception {
        startBatching(List.of(), 4, 50, 200);
        telemetry(1, "dev-1");
        telemetry(2, "dev-1");

        assertEquals(List.of("{\"items\":[{\"n\":1},{\"n\":2}]}"), received(1));
    }

    @Test
    void sendsALoneEventToTheSingleEndpoint() throws Exception {
        startBatching(List.of(), 4, 50, 20);
        telemetry(1, "dev-1");

        assertEquals(List.of("{\"n\":1}"), received(1));
        assertEquals(IngestClient.TIMESTAMPED, paths.poll());
    }

    @Test
    void registrationFlushesBufferedTelemetryOfItsDeviceFirst() throws Exception {
        startBatching(List.of(), 4, 50, 60_000);
        telemetry(1, "dev-1");
        telemetry(2, "dev-2");
        client.post(IngestClient.REGISTRATION, Map.of("ep", "dev-1"), "dev-1");

        assertEquals(List.of("{\"items\":[{\"n\":1},{\"n\":2}]}", "{\"ep\":\"dev-1\"}"), received(2));
    }

    @Test
    void registrationOfAnotherDeviceDoesNotFlushTheBuffer() throws Exception {
        startBatching(List.of(), 4, 50, 60_000);
        telemetry(1, "dev-1");
        client.post(IngestClient.REGISTRATION, Map.of("ep", "dev-2"), "dev-2");

        assertEquals(List.of("{\"ep\":\"dev-2\"}"), received(1));
    }

    @Test
    void batchWaitsForTheRequestInFlightOfItsDevice() throws Exception {
        startBatching(List.of(), 4, 2, 60_000);
        client.post(IngestClient.TIMESTAMPED, Map.of("held", true), "dev-1");
        assertEquals(HELD, bodies.poll(5, TimeUnit.SECONDS));
        telemetry(1, "dev-1");
        telemetry(2, "dev-2");
        assertEquals(null, bodies.poll(300, TimeUnit.MILLISECONDS));

        release.countDown();
        assertEquals("{\"items\":[{\"n\":1},{\"n\":2}]}", bodies.poll(5, TimeUnit.SECONDS));
    }

    @Test
    void stopFlushesBufferedTelemetry() throws Exception {
        startBatching(List.of(), 4, 50, 60_000);
        telemetry(1, "dev-1");
        telemetry(2, "dev-2");
        client.stop();

        assertEquals("{\"items\":[{\"n\":1},{\"n\":2}]}", bodies.poll());
    }

    @Test
    void retriesABatchAfterAServerError() throws Exception {
        startBatching(List.of(503), 4, 2, 60_000);
        telemetry(1, "dev-1");
        telemetry(2, "dev-2");

        String batch = "{\"items\":[{\"n\":1},{\"n\":2}]}";
        assertEquals(List.of(batch, batch), received(2));
    }

    @Test
    void reportsRejectedItemsAndRetriesFailedOnesAlone() throws Exception {
        startBatching(List.of(), 4, 3, 60_000);
        answerBodies.add("{\"accepted\":1,\"rejected\":["
                + "{\"index\":0,\"status\":403,\"detail\":\"no\",\"code\":\"transport_downgrade\"},"
                + "{\"index\":2,\"status\":500,\"detail\":\"Internal error.\"},"
                + "{\"index\":9,\"status\":400,\"detail\":\"unknown item\"}]}");
        BlockingQueue<String> rejections = new LinkedBlockingQueue<>();
        for (int n = 1; n <= 3; n++) {
            String deviceId = "dev-" + n;
            client.postTelemetry(Map.of("n", n), deviceId,
                    (status, body) -> rejections.add(deviceId + " " + status + " " + body));
        }

        assertEquals(List.of("{\"items\":[{\"n\":1},{\"n\":2},{\"n\":3}]}", "{\"n\":3}"), received(2));
        assertEquals(1, rejections.size());
        String rejection = rejections.poll();
        assertTrue(rejection.startsWith("dev-1 403 "));
        assertTrue(new IngestForwarder(client, new ObjectMapper()).isDowngrade(rejection.substring(10)));
    }

    @Test
    void sendsItemsOneByOneWhenTheBatchIsRefused() throws Exception {
        startBatching(List.of(404), 4, 3, 60_000);
        telemetry(1, "dev-1");
        telemetry(2, "dev-1");
        telemetry(3, "dev-2");

        List<String> received = received(4);
        assertEquals("{\"items\":[{\"n\":1},{\"n\":2},{\"n\":3}]}", received.get(0));
        assertEquals(Set.of("{\"n\":1}", "{\"n\":2}", "{\"n\":3}"), Set.copyOf(received.subList(1, 4)));
        assertTrue(received.indexOf("{\"n\":1}") < received.indexOf("{\"n\":2}"));
    }

    @Test
    void countsBufferedEventsAgainstTheQueueLimit() throws Exception {
        start(List.of());
        client.stop();
        client = new IngestClient("http://127.0.0.1:" + server.getAddress().getPort(), new ObjectMapper(),
                "test-token", 10, 1, 1, 50, 200);
        for (int n = 1; n <= 3; n++) {
            telemetry(n, "dev-" + n);
        }

        assertEquals(List.of("{\"items\":[{\"n\":1},{\"n\":2}]}"), received(1));
    }

    @Test
    void parsesAndClampsIntegerSettings() {
        assertEquals(50, IngestClient.parseInt("X", null, 50, 1, 500));
        assertEquals(50, IngestClient.parseInt("X", "many", 50, 1, 500));
        assertEquals(1, IngestClient.parseInt("X", "0", 50, 1, 500));
        assertEquals(500, IngestClient.parseInt("X", " 9999 ", 50, 1, 500));
    }
}
