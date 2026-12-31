/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotEquals;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.net.Inet4Address;
import java.net.InetSocketAddress;
import java.time.Instant;
import java.util.EnumSet;
import java.util.List;
import java.util.Map;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;

import org.eclipse.californium.core.coap.CoAP;
import org.eclipse.californium.core.coap.Request;
import org.eclipse.californium.elements.AddressEndpointContext;
import org.eclipse.leshan.core.LwM2m.LwM2mVersion;
import org.eclipse.leshan.core.endpoint.EndpointUri;
import org.eclipse.leshan.core.node.LwM2mObjectInstance;
import org.eclipse.leshan.core.node.LwM2mPath;
import org.eclipse.leshan.core.node.LwM2mSingleResource;
import org.eclipse.leshan.core.node.TimestampedLwM2mNode;
import org.eclipse.leshan.core.node.TimestampedLwM2mNodes;
import org.eclipse.leshan.core.observation.ObservationIdentifier;
import org.eclipse.leshan.core.observation.SingleObservation;
import org.eclipse.leshan.core.peer.IpPeer;
import org.eclipse.leshan.core.request.BindingMode;
import org.eclipse.leshan.core.request.ContentFormat;
import org.eclipse.leshan.core.request.SendRequest;
import org.eclipse.leshan.core.response.ObserveResponse;
import org.eclipse.leshan.server.registration.InMemoryRegistrationStore;
import org.eclipse.leshan.server.registration.Registration;
import org.eclipse.leshan.server.registration.RegistrationUpdate;
import org.junit.jupiter.api.Test;
import org.slf4j.LoggerFactory;
import org.slf4j.event.KeyValuePair;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.sun.net.httpserver.HttpServer;

import ch.qos.logback.classic.Logger;
import ch.qos.logback.classic.spi.ILoggingEvent;
import ch.qos.logback.core.read.ListAppender;

class IngestForwarderTest {
    private final ObjectMapper mapper = LeshanSvr.createMapper();

    private static Registration.Builder registration() {
        return new Registration.Builder("id", "ep",
                new IpPeer(new InetSocketAddress(Inet4Address.getLoopbackAddress(), 5683)),
                new EndpointUri("coap", "localhost", 5683));
    }

    private ObjectNode reachability(Registration registration) {
        ObjectNode node = mapper.createObjectNode();
        IngestForwarder.putReachability(node, registration);
        return node;
    }

    private JsonNode notification(String path, ObserveResponse response) {
        return new IngestForwarder(null, mapper).notification(registration().build(),
                IngestForwarder.notifiedNodes(new LwM2mPath(path), response));
    }

    @Test
    void recognizesFirmwareUpdateReports() {
        ObserveResponse state = ObserveResponse.success(LwM2mSingleResource.newIntegerResource(3, 1));
        ObserveResponse value = ObserveResponse.success(LwM2mSingleResource.newFloatResource(5700, 1.0));

        assertTrue(IngestForwarder.reportsFirmwareUpdate(
                IngestForwarder.notifiedNodes(new LwM2mPath("/5/0/3"), state)));
        assertFalse(IngestForwarder.reportsFirmwareUpdate(
                IngestForwarder.notifiedNodes(new LwM2mPath("/3303/0/5700"), value)));
    }

    private static TimestampedLwM2mNodes sent(String path, LwM2mSingleResource resource) {
        return TimestampedLwM2mNodes.builder().put(null, new LwM2mPath(path), resource).build();
    }

    @Test
    void postsFirmwareReportsAloneWhileTelemetryIsBuffered() throws Exception {
        BlockingQueue<String> requests = new LinkedBlockingQueue<>();
        HttpServer server = HttpServer.create(new InetSocketAddress(Inet4Address.getLoopbackAddress(), 0), 0);
        server.createContext("/", exchange -> {
            JsonNode body = mapper.readTree(exchange.getRequestBody().readAllBytes());
            requests.add(exchange.getRequestURI().getPath() + " "
                    + body.at("/val/0").elements().next().path("nodes").fieldNames().next());
            exchange.sendResponseHeaders(201, -1);
            exchange.close();
        });
        server.start();
        IngestClient ingest = new IngestClient("http://127.0.0.1:" + server.getAddress().getPort(), mapper,
                "tok", 10, 4, 10, 50, 60_000);
        try {
            IngestForwarder forwarder = new IngestForwarder(ingest, mapper);
            Registration other = new Registration.Builder("id-other", "ep-other",
                    new IpPeer(new InetSocketAddress(Inet4Address.getLoopbackAddress(), 5684)),
                    new EndpointUri("coap", "localhost", 5683)).build();
            forwarder.dataReceived(other, sent("/3303/0/5700", LwM2mSingleResource.newFloatResource(5700, 1.0)), null);

            forwarder.dataReceived(registration().build(),
                    sent("/5/0/3", LwM2mSingleResource.newIntegerResource(3, 1)), null);
            assertEquals(IngestClient.TIMESTAMPED + " /5/0/3", requests.poll(5, TimeUnit.SECONDS));

            SingleObservation observation = new SingleObservation(
                    new ObservationIdentifier(new EndpointUri("coap", "localhost", 5683), new byte[] {1}),
                    "id", new LwM2mPath("/5/0/5"), ContentFormat.CBOR, Map.of(), Map.of());
            forwarder.onResponse(observation, registration().build(),
                    ObserveResponse.success(LwM2mSingleResource.newIntegerResource(5, 1)));
            assertEquals(IngestClient.TIMESTAMPED + " /5/0/5", requests.poll(5, TimeUnit.SECONDS));
            assertTrue(requests.isEmpty());
        } finally {
            ingest.stop();
            server.stop(0);
        }
        assertEquals(IngestClient.TIMESTAMPED + " /3303/0/5700", requests.poll());
    }

    private static Map<String, Object> kvpMap(ILoggingEvent event) {
        java.util.Map<String, Object> map = new java.util.HashMap<>();
        if (event.getKeyValuePairs() != null) {
            for (KeyValuePair kvp : event.getKeyValuePairs()) {
                map.put(kvp.key, kvp.value);
            }
        }
        return map;
    }

    @Test
    void marksNotificationsAsObserve() {
        Instant before = Instant.now();
        JsonNode body = notification("/3303/0/5700",
                ObserveResponse.success(LwM2mSingleResource.newFloatResource(5700, 21.5)));
        Instant after = Instant.now();

        assertEquals("ep", body.path("ep").asText());
        assertEquals("plaintext", body.path("transport_security").asText());
        assertEquals("observe", body.path("source").asText());
        JsonNode entry = body.at("/val/0");
        String tsKey = entry.fieldNames().next();
        assertNotEquals("null", tsKey);
        Instant stamped = Instant.parse(tsKey);
        assertFalse(stamped.isBefore(before));
        assertFalse(stamped.isAfter(after));
        assertEquals("21.5",
                entry.path(tsKey).path("nodes").path("/3303/0/5700").path("value").asText());
    }

    @Test
    void flattensAnObjectInstance() {
        JsonNode entry = notification("/5/0", ObserveResponse.success(new LwM2mObjectInstance(0,
                LwM2mSingleResource.newIntegerResource(3, 0), LwM2mSingleResource.newIntegerResource(5, 7))))
                .at("/val/0");
        String tsKey = entry.fieldNames().next();
        assertNotEquals("null", tsKey);
        JsonNode nodes = entry.path(tsKey).path("nodes");

        assertEquals(2, nodes.size());
        assertEquals("0", nodes.path("/5/0/3").path("value").asText());
        assertEquals("7", nodes.path("/5/0/5").path("value").asText());
    }

    @Test
    void logsReplacedExistingOnRegistration() {
        Logger logger = (Logger) LoggerFactory.getLogger(IngestForwarder.class);
        ListAppender<ILoggingEvent> appender = new ListAppender<>();
        appender.start();
        logger.addAppender(appender);
        try {
            IngestClient ingest = new IngestClient("http://127.0.0.1:1", mapper, "tok", 10);
            try {
                IngestForwarder forwarder = new IngestForwarder(ingest, mapper);
                Registration first = registration().build();
                Registration second = new Registration.Builder("id-2", "ep",
                        new IpPeer(new InetSocketAddress(Inet4Address.getLoopbackAddress(), 5684)),
                        new EndpointUri("coap", "localhost", 5683)).build();

                forwarder.registered(first, null, List.of());
                forwarder.registered(second, first, List.of());

                List<Map<String, Object>> regEvents = appender.list.stream()
                        .map(IngestForwarderTest::kvpMap)
                        .filter(kvp -> "device.registered".equals(kvp.get("event")))
                        .toList();
                assertEquals(2, regEvents.size());
                assertEquals(false, regEvents.get(0).get("replaced_existing"));
                assertEquals(5683, regEvents.get(0).get("peer_port"));
                assertEquals(true, regEvents.get(1).get("replaced_existing"));
                assertEquals(5684, regEvents.get(1).get("peer_port"));
                long portChangeEvents = appender.list.stream()
                        .map(IngestForwarderTest::kvpMap)
                        .filter(kvp -> "device.peer_port_changed".equals(kvp.get("event")))
                        .count();
                assertEquals(0, portChangeEvents);
            } finally {
                ingest.stop();
            }
        } finally {
            logger.detachAppender(appender);
        }
    }

    @Test
    void logsPeerPortChangeOnUpdateAndSend() {
        Logger logger = (Logger) LoggerFactory.getLogger(IngestForwarder.class);
        ListAppender<ILoggingEvent> appender = new ListAppender<>();
        appender.start();
        logger.addAppender(appender);
        try {
            IngestClient ingest = new IngestClient("http://127.0.0.1:1", mapper, "tok", 10);
            try {
                IngestForwarder forwarder = new IngestForwarder(ingest, mapper);
                Registration reg1 = new Registration.Builder("id-1", "ep-nat",
                        new IpPeer(new InetSocketAddress(Inet4Address.getLoopbackAddress(), 40001)),
                        new EndpointUri("coap", "localhost", 5683)).build();
                forwarder.registered(reg1, null, List.of());

                // RegistrationUpdate with a new UDP source port
                IpPeer peer2 = new IpPeer(new InetSocketAddress(Inet4Address.getLoopbackAddress(), 40002));
                Registration reg2 = new Registration.Builder("id-1", "ep-nat", peer2,
                        new EndpointUri("coap", "localhost", 5683)).build();
                RegistrationUpdate update = new RegistrationUpdate(
                        "id-1", peer2, null, null, null, null, null, null, null, null, null, null);
                forwarder.updated(update, reg2, reg1);

                // LwM2M Send arriving from a new NAT UDP source port in Californium sourceContext
                Request coapReq = new Request(CoAP.Code.POST);
                coapReq.setSourceContext(new AddressEndpointContext(
                        new InetSocketAddress(Inet4Address.getLoopbackAddress(), 40003)));
                TimestampedLwM2mNodes data = TimestampedLwM2mNodes.builder()
                        .put(null, new LwM2mPath("/3303/0/5700"),
                                LwM2mSingleResource.newFloatResource(5700, 21.5))
                        .build();
                SendRequest sendReq = new SendRequest(ContentFormat.SENML_CBOR, data, coapReq);
                forwarder.dataReceived(reg2, data, sendReq);

                // Same port again should not emit a duplicate change event
                forwarder.dataReceived(reg2, data, sendReq);

                // Unregister clears tracked port so a fresh registration does not report a change
                forwarder.unregistered(reg2, List.of(), false, null);
                Registration reg3 = new Registration.Builder("id-3", "ep-nat",
                        new IpPeer(new InetSocketAddress(Inet4Address.getLoopbackAddress(), 40004)),
                        new EndpointUri("coap", "localhost", 5683)).build();
                forwarder.registered(reg3, null, List.of());

                List<Map<String, Object>> portChanges = appender.list.stream()
                        .map(IngestForwarderTest::kvpMap)
                        .filter(kvp -> "device.peer_port_changed".equals(kvp.get("event")))
                        .toList();
                assertEquals(2, portChanges.size());
                assertEquals("ep-nat", portChanges.get(0).get("device_id"));
                assertEquals(40001, portChanges.get(0).get("old_port"));
                assertEquals(40002, portChanges.get(0).get("new_port"));
                assertEquals("ep-nat", portChanges.get(1).get("device_id"));
                assertEquals(40002, portChanges.get(1).get("old_port"));
                assertEquals(40003, portChanges.get(1).get("new_port"));
            } finally {
                ingest.stop();
            }
        } finally {
            logger.detachAppender(appender);
        }
    }

    @Test
    void attachesDeviceIdOnObservationCancelled() {
        Logger logger = (Logger) LoggerFactory.getLogger(IngestForwarder.class);
        ListAppender<ILoggingEvent> appender = new ListAppender<>();
        appender.start();
        logger.addAppender(appender);
        try {
            InMemoryRegistrationStore store = new InMemoryRegistrationStore();
            Registration reg = registration().build();
            store.addRegistration(reg);
            SingleObservation obs = new SingleObservation(
                    new ObservationIdentifier(new EndpointUri("coap", "localhost", 5683), new byte[] {1}),
                    reg.getId(), new LwM2mPath("/3303/0/5700"), ContentFormat.CBOR, Map.of(), Map.of());

            IngestForwarder forwarder = new IngestForwarder(null, mapper, store);
            forwarder.cancelled(obs);

            List<Map<String, Object>> cancelled = appender.list.stream()
                    .map(IngestForwarderTest::kvpMap)
                    .filter(kvp -> "observation.cancelled".equals(kvp.get("event")))
                    .toList();
            assertEquals(1, cancelled.size());
            assertEquals("ep", cancelled.get(0).get("device_id"));
        } finally {
            logger.detachAppender(appender);
        }
    }

    @Test
    void keepsTheTimestampsOfHistoricalValues() {
        Instant first = Instant.parse("2026-01-01T00:00:00Z");
        Instant second = Instant.parse("2026-01-01T00:00:01Z");
        JsonNode val = notification("/3303/0/5700", ObserveResponse.success(List.of(
                new TimestampedLwM2mNode(second, LwM2mSingleResource.newFloatResource(5700, 2.0)),
                new TimestampedLwM2mNode(first, LwM2mSingleResource.newFloatResource(5700, 1.0))))).path("val");

        assertEquals(2, val.size());
        for (JsonNode entry : val) {
            String expected = entry.has(first.toString()) ? "1.0" : "2.0";
            assertEquals(expected, entry.elements().next().path("nodes").path("/3303/0/5700").path("value").asText());
        }
    }

    @Test
    void forwardsLifetimeAndBinding() {
        ObjectNode node = reachability(registration().lifeTimeInSec(300L)
                .lwM2mVersion(LwM2mVersion.V1_1).bindingMode(EnumSet.of(BindingMode.U)).build());
        assertEquals(300, node.get("lifetime").asLong());
        assertEquals("U", node.get("binding_mode").asText());
    }

    @Test
    void marksLwm2m11QueueModeWithQ() {
        ObjectNode node = reachability(registration().lwM2mVersion(LwM2mVersion.V1_1)
                .bindingMode(EnumSet.of(BindingMode.U)).queueMode(true).build());
        assertEquals("UQ", node.get("binding_mode").asText());
    }

    @Test
    void keepsLwm2m10QueueBindingOnce() {
        ObjectNode node = reachability(registration().lwM2mVersion(LwM2mVersion.V1_0)
                .bindingMode(EnumSet.of(BindingMode.U, BindingMode.Q)).build());
        assertEquals("UQ", node.get("binding_mode").asText());
        assertFalse(node.get("binding_mode").asText().endsWith("QQ"));
    }
}
