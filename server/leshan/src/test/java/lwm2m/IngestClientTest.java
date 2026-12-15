/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertThrows;

import java.io.IOException;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;

import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.HttpServer;

import lwm2m.logging.RequestId;

/** Runs IngestClient against a local HTTP server that answers with a list of status codes. */
class IngestClientTest {
    private HttpServer server;
    private IngestClient client;
    private final BlockingQueue<String> bodies = new LinkedBlockingQueue<>();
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
            bodies.add(new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8));
            Integer status = answers.poll();
            exchange.sendResponseHeaders(status == null ? 201 : status, -1);
            exchange.close();
        });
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
}
