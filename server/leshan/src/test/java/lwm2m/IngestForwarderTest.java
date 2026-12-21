/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;

import java.net.Inet4Address;
import java.net.InetSocketAddress;
import java.util.EnumSet;

import org.eclipse.leshan.core.LwM2m.LwM2mVersion;
import org.eclipse.leshan.core.endpoint.EndpointUri;
import org.eclipse.leshan.core.peer.IpPeer;
import org.eclipse.leshan.core.request.BindingMode;
import org.eclipse.leshan.server.registration.Registration;
import org.junit.jupiter.api.Test;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;

class IngestForwarderTest {
    private final ObjectMapper mapper = new ObjectMapper();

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

    @Test
    void reportsPlaintextTransportForUnsecuredPeer() {
        assertEquals("plaintext", lwm2m.security.EndpointAuthorizer.transportSecurity(registration().build()));
    }
}
