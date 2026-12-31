/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m.security;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.util.List;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;

import org.eclipse.californium.core.coap.CoAP.ResponseCode;
import org.eclipse.californium.core.coap.MediaTypeRegistry;
import org.eclipse.californium.core.coap.Request;
import org.eclipse.californium.core.coap.Response;
import org.eclipse.californium.core.config.CoapConfig;
import org.eclipse.californium.core.network.CoapEndpoint;
import org.eclipse.californium.elements.DtlsEndpointContext;
import org.eclipse.californium.elements.config.Configuration;
import org.eclipse.californium.elements.config.SystemConfig;
import org.eclipse.californium.elements.config.UdpConfig;
import org.eclipse.californium.scandium.DTLSConnector;
import org.eclipse.californium.scandium.config.DtlsConfig;
import org.eclipse.californium.scandium.config.DtlsConfig.DtlsRole;
import org.eclipse.californium.scandium.config.DtlsConnectorConfig;
import org.eclipse.californium.scandium.dtls.CertificateType;
import org.eclipse.californium.scandium.dtls.cipher.CipherSuite;
import org.eclipse.californium.scandium.dtls.x509.SingleCertificateProvider;
import org.eclipse.californium.scandium.dtls.x509.StaticCertificateVerifier;
import org.eclipse.leshan.core.endpoint.Protocol;
import org.eclipse.leshan.core.model.ObjectLoader;
import org.eclipse.leshan.server.LeshanServer;
import org.eclipse.leshan.server.registration.InMemoryRegistrationStore;
import org.eclipse.leshan.server.registration.Registration;
import org.junit.jupiter.api.AfterAll;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.HttpServer;

import lwm2m.IngestClient;
import lwm2m.IngestForwarder;
import lwm2m.LeshanSvrAccess;

/** Runs the production Leshan wiring with the committed test PKI (devtools/test-pki). */
class DtlsRegistrationTest {
    static final Path PKI = Path.of(System.getProperty("flownexus.test.pki.dir", "../../devtools/test-pki"));
    static final Path DEVICES = PKI.resolve("devices");
    static final ObjectMapper MAPPER = LeshanSvrAccess.mapper();

    static LeshanServer server;
    static InMemoryRegistrationStore store;
    static HttpServer django;
    static IngestClient ingest;
    static String coaps;
    static String coap;
    static final BlockingQueue<JsonNode> registrations = new LinkedBlockingQueue<>();
    static final BlockingQueue<JsonNode> sends = new LinkedBlockingQueue<>();

    @BeforeAll
    static void start() throws Exception {
        django = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        django.createContext("/", exchange -> {
            JsonNode body = MAPPER.readTree(new String(exchange.getRequestBody().readAllBytes(),
                    StandardCharsets.UTF_8));
            int status = 201;
            String answer = "{}";
            if (exchange.getRequestURI().getPath().endsWith("/batch")) {
                status = 404;
            } else if (exchange.getRequestURI().getPath().equals(IngestClient.REGISTRATION)) {
                registrations.add(body);
                String ep = body.path("ep").asText();
                if ("forbidden-plain".equals(ep)) {
                    status = 403;
                    answer = "{\"detail\": \"uses DTLS\", \"code\": \"transport_downgrade\"}";
                } else if ("bad-token-plain".equals(ep)) {
                    status = 403;
                    answer = "{\"detail\": \"Authentication credentials were not provided.\"}";
                }
            } else {
                sends.add(body);
                if ("send-plain".equals(body.path("ep").asText())) {
                    status = 403;
                    answer = "{\"detail\": \"uses DTLS\", \"code\": \"transport_downgrade\"}";
                }
            }
            byte[] bytes = answer.getBytes(StandardCharsets.UTF_8);
            exchange.getResponseHeaders().add("Content-Type", "application/json");
            exchange.sendResponseHeaders(status, bytes.length);
            exchange.getResponseBody().write(bytes);
            exchange.close();
        });
        django.start();
        ingest = new IngestClient("http://127.0.0.1:" + django.getAddress().getPort(), MAPPER, "token");
        store = new GuardedRegistrationStore();
        server = LeshanSvrAccess.create(new IngestForwarder(ingest, MAPPER, store), ObjectLoader.loadAllDefault(),
                new TransportConfig(PKI.resolve("server"), true),
                PemCredentials.loadServer(PKI.resolve("server"), "leshan"), store);
        server.start();
        coaps = server.getEndpoint(Protocol.COAPS).getURI().toString();
        coap = server.getEndpoint(Protocol.COAP).getURI().toString();
    }

    @AfterAll
    static void stop() {
        server.destroy();
        ingest.stop();
        django.stop(0);
    }

    @BeforeEach
    void clear() {
        registrations.clear();
        sends.clear();
    }

    static Configuration clientConfig(CipherSuite suite) {
        Configuration c = new Configuration(CoapConfig.DEFINITIONS, DtlsConfig.DEFINITIONS, UdpConfig.DEFINITIONS,
                SystemConfig.DEFINITIONS);
        c.set(DtlsConfig.DTLS_ROLE, DtlsRole.CLIENT_ONLY);
        c.set(DtlsConfig.DTLS_CONNECTION_ID_LENGTH, 0);
        c.set(CoapConfig.MAX_RETRANSMIT, 1);
        c.setAsList(DtlsConfig.DTLS_CIPHER_SUITES, suite);
        return c;
    }

    static CoapEndpoint dtlsClient(String set, CipherSuite suite) throws Exception {
        Configuration c = clientConfig(suite);
        Path dir = DEVICES.resolve(set);
        DtlsConnectorConfig cfg = DtlsConnectorConfig.builder(c)
                .setCertificateIdentityProvider(new SingleCertificateProvider(
                        PemCredentials.loadEcPrivateKey(dir.resolve("device.key")),
                        PemCredentials.loadCertificates(dir.resolve("device-chain.pem")), CertificateType.X_509))
                .setCertificateVerifier(StaticCertificateVerifier.builder()
                        .setTrustedCertificates(PemCredentials.loadCertificates(PKI.resolve("server/ca-root.pem")))
                        .build())
                .build();
        CoapEndpoint ep = new CoapEndpoint.Builder().setConfiguration(c).setConnector(new DTLSConnector(cfg)).build();
        ep.start();
        return ep;
    }

    static CoapEndpoint dtlsClient(String set) throws Exception {
        return dtlsClient(set, CipherSuite.TLS_ECDHE_ECDSA_WITH_AES_128_CCM_8);
    }

    static CoapEndpoint plainClient() throws Exception {
        CoapEndpoint ep = CoapEndpoint.builder()
                .setConfiguration(clientConfig(CipherSuite.TLS_ECDHE_ECDSA_WITH_AES_128_CCM_8)).build();
        ep.start();
        return ep;
    }

    static Response register(CoapEndpoint client, String base, String ep) throws Exception {
        Request req = Request.newPost();
        req.setURI(base + "/rd?ep=" + ep + "&lt=300&lwm2m=1.1&b=U");
        req.getOptions().setContentFormat(MediaTypeRegistry.APPLICATION_LINK_FORMAT);
        req.setPayload("</1/0>,</3/0>");
        return req.send(client).waitForResponse(8000);
    }

    static JsonNode nextRegistration(String ep) throws InterruptedException {
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(5);
        while (System.nanoTime() < deadline) {
            JsonNode node = registrations.poll(100, TimeUnit.MILLISECONDS);
            if (node != null && ep.equals(node.path("ep").asText())) {
                return node;
            }
        }
        return null;
    }

    @Test
    void cnMatchingEndpointRegistersWithCidAndReportsDtls() throws Exception {
        CoapEndpoint c = dtlsClient("e2e-dtls-1");
        try {
            Response r = register(c, coaps, "e2e-dtls-1");
            assertNotNull(r);
            assertEquals(ResponseCode.CREATED, r.getCode());
            assertNotNull(r.getSourceContext().get(DtlsEndpointContext.KEY_WRITE_CONNECTION_ID), "server CID");
            Registration reg = server.getRegistrationService().getByEndpoint("e2e-dtls-1");
            assertEquals("dtls_x509", EndpointAuthorizer.transportSecurity(reg));
            assertEquals("dtls_x509", nextRegistration("e2e-dtls-1").path("transport_security").asText());

            CoapEndpoint plain = plainClient();
            try {
                assertEquals(ResponseCode.FORBIDDEN, register(plain, coap, "e2e-dtls-1").getCode());
                Request upd = Request.newPost();
                upd.setURI(coap + "/rd/" + reg.getId());
                assertEquals(ResponseCode.BAD_REQUEST, upd.send(plain).waitForResponse(8000).getCode());
            } finally {
                plain.destroy();
            }
            assertEquals(reg.getId(), server.getRegistrationService().getByEndpoint("e2e-dtls-1").getId());

            Request upd = Request.newPost();
            upd.setURI(coaps + "/rd/" + reg.getId());
            assertEquals(ResponseCode.CHANGED, upd.send(c).waitForResponse(8000).getCode());
            assertEquals("dtls_x509", nextRegistration("e2e-dtls-1").path("transport_security").asText());

            Request dp = Request.newPost();
            dp.setURI(coaps + "/dp");
            dp.getOptions().setContentFormat(MediaTypeRegistry.APPLICATION_SENML_JSON);
            dp.setPayload("[{\"bn\":\"/3/0/\",\"n\":\"0\",\"vs\":\"acme\"}]");
            assertEquals(ResponseCode.CHANGED, dp.send(c).waitForResponse(8000).getCode());
            JsonNode send = sends.poll(5, TimeUnit.SECONDS);
            assertNotNull(send);
            assertEquals("e2e-dtls-1", send.path("ep").asText());
            assertEquals("dtls_x509", send.path("transport_security").asText());
            Request dereg = Request.newDelete();
            dereg.setURI(coaps + "/rd/" + reg.getId());
            assertEquals(ResponseCode.DELETED, dereg.send(c).waitForResponse(8000).getCode());
            JsonNode gone = nextRegistration("e2e-dtls-1");
            assertEquals("unregistered", gone.path("event").asText());
            assertEquals("dtls_x509", gone.path("transport_security").asText());
        } finally {
            c.destroy();
        }
    }

    @Test
    void gcmCipherSuiteIsAccepted() throws Exception {
        CoapEndpoint c = dtlsClient("e2e-dtls-2", CipherSuite.TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256);
        try {
            Response r = register(c, coaps, "e2e-dtls-2");
            assertEquals(ResponseCode.CREATED, r.getCode());
            assertEquals("TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256",
                    r.getSourceContext().get(DtlsEndpointContext.KEY_CIPHER));
        } finally {
            c.destroy();
        }
    }

    @Test
    void cnMismatchIsForbiddenAndNotForwarded() throws Exception {
        CoapEndpoint c = dtlsClient("e2e-dtls-1");
        try {
            assertEquals(ResponseCode.FORBIDDEN, register(c, coaps, "e2e-dtls-2").getCode());
            assertNull(server.getRegistrationService().getByEndpoint("e2e-dtls-2"));
            assertNull(nextRegistration("e2e-dtls-2"));
        } finally {
            c.destroy();
        }
    }

    @Test
    void missingClientAuthEkuFailsHandshake() throws Exception {
        assertHandshakeFails("no-client-auth");
    }

    @Test
    void untrustedCaFailsHandshake() throws Exception {
        assertHandshakeFails("untrusted-ca");
    }

    @Test
    void plaintextEndpointRegistersAndReportsPlaintext() throws Exception {
        CoapEndpoint plain = plainClient();
        try {
            assertEquals(ResponseCode.CREATED, register(plain, coap, "plain-1").getCode());
            assertEquals("plaintext", nextRegistration("plain-1").path("transport_security").asText());
        } finally {
            plain.destroy();
        }
    }

    @Test
    void plaintextRegistrationForbiddenByDjangoIsEvicted() throws Exception {
        CoapEndpoint plain = plainClient();
        try {
            assertEquals(ResponseCode.CREATED, register(plain, coap, "forbidden-plain").getCode());
            assertNotNull(nextRegistration("forbidden-plain"));
            long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(5);
            while (store.getRegistrationByEndpoint("forbidden-plain") != null && System.nanoTime() < deadline) {
                Thread.sleep(50);
            }
            assertNull(store.getRegistrationByEndpoint("forbidden-plain"));
        } finally {
            plain.destroy();
        }
    }

    @Test
    void plaintextSendForbiddenByDjangoEvictsRegistration() throws Exception {
        CoapEndpoint plain = plainClient();
        try {
            assertEquals(ResponseCode.CREATED, register(plain, coap, "send-plain").getCode());
            assertNotNull(nextRegistration("send-plain"));
            assertNotNull(store.getRegistrationByEndpoint("send-plain"));
            Request dp = Request.newPost();
            dp.setURI(coap + "/dp");
            dp.getOptions().setContentFormat(MediaTypeRegistry.APPLICATION_SENML_JSON);
            dp.setPayload("[{\"bn\":\"/3/0/\",\"n\":\"0\",\"vs\":\"acme\"}]");
            assertEquals(ResponseCode.CHANGED, dp.send(plain).waitForResponse(8000).getCode());
            long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(5);
            while (store.getRegistrationByEndpoint("send-plain") != null && System.nanoTime() < deadline) {
                Thread.sleep(50);
            }
            assertNull(store.getRegistrationByEndpoint("send-plain"));
        } finally {
            plain.destroy();
        }
    }

    @Test
    void forbiddenWithoutDowngradeCodeKeepsRegistration() throws Exception {
        CoapEndpoint plain = plainClient();
        try {
            assertEquals(ResponseCode.CREATED, register(plain, coap, "bad-token-plain").getCode());
            assertNotNull(nextRegistration("bad-token-plain"));
            Thread.sleep(300);
            assertNotNull(store.getRegistrationByEndpoint("bad-token-plain"));
        } finally {
            plain.destroy();
        }
    }

    static void assertHandshakeFails(String set) throws Exception {
        CoapEndpoint c = dtlsClient(set);
        try {
            Request req = Request.newPost();
            req.setURI(coaps + "/rd?ep=e2e-dtls-1&lt=300&lwm2m=1.1&b=U");
            req.setPayload("</1/0>");
            assertNull(req.send(c).waitForResponse(8000));
            assertNotNull(req.getSendError());
        } finally {
            c.destroy();
        }
    }

    @Test
    void plaintextDisabledStartsOnlyDtls() throws Exception {
        InMemoryRegistrationStore other = new GuardedRegistrationStore();
        LeshanServer dtlsOnly = LeshanSvrAccess.create(new IngestForwarder(ingest, MAPPER, other),
                ObjectLoader.loadAllDefault(), new TransportConfig(PKI.resolve("server"), false),
                PemCredentials.loadServer(PKI.resolve("server"), "leshan"), other);
        try {
            assertNotNull(dtlsOnly.getEndpoint(Protocol.COAPS));
            assertNull(dtlsOnly.getEndpoint(Protocol.COAP));
            assertTrue(List.of(dtlsOnly.getEndpoints().toArray()).size() == 1);
        } finally {
            dtlsOnly.destroy();
        }
    }
}
