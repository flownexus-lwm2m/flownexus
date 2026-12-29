/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.net.Inet4Address;
import java.net.InetSocketAddress;
import java.time.Instant;
import java.util.EnumSet;
import java.util.List;

import org.eclipse.leshan.core.LwM2m.LwM2mVersion;
import org.eclipse.leshan.core.endpoint.EndpointUri;
import org.eclipse.leshan.core.node.LwM2mObjectInstance;
import org.eclipse.leshan.core.node.LwM2mPath;
import org.eclipse.leshan.core.node.LwM2mSingleResource;
import org.eclipse.leshan.core.node.TimestampedLwM2mNode;
import org.eclipse.leshan.core.peer.IpPeer;
import org.eclipse.leshan.core.request.BindingMode;
import org.eclipse.leshan.core.response.ObserveResponse;
import org.eclipse.leshan.server.registration.Registration;
import org.junit.jupiter.api.Test;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;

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

    @Test
    void marksNotificationsAsObserve() {
        JsonNode body = notification("/3303/0/5700",
                ObserveResponse.success(LwM2mSingleResource.newFloatResource(5700, 21.5)));

        assertEquals("ep", body.path("ep").asText());
        assertEquals("plaintext", body.path("transport_security").asText());
        assertEquals("observe", body.path("source").asText());
        assertEquals("21.5",
                body.at("/val/0/null/nodes").path("/3303/0/5700").path("value").asText());
    }

    @Test
    void flattensAnObjectInstance() {
        JsonNode nodes = notification("/5/0", ObserveResponse.success(new LwM2mObjectInstance(0,
                LwM2mSingleResource.newIntegerResource(3, 0), LwM2mSingleResource.newIntegerResource(5, 7))))
                .at("/val/0/null/nodes");

        assertEquals(2, nodes.size());
        assertEquals("0", nodes.path("/5/0/3").path("value").asText());
        assertEquals("7", nodes.path("/5/0/5").path("value").asText());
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
