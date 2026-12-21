/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m;

import java.time.Instant;
import java.util.Collection;
import java.util.EnumSet;
import java.util.Map;

import org.eclipse.leshan.core.node.LwM2mNode;
import org.eclipse.leshan.core.node.LwM2mPath;
import org.eclipse.leshan.core.node.TimestampedLwM2mNodes;
import org.eclipse.leshan.core.observation.Observation;
import org.eclipse.leshan.core.request.BindingMode;
import org.eclipse.leshan.core.request.SendRequest;
import org.eclipse.leshan.server.registration.Registration;
import org.eclipse.leshan.server.registration.RegistrationListener;
import org.eclipse.leshan.server.registration.RegistrationStore;
import org.eclipse.leshan.server.registration.RegistrationUpdate;
import org.eclipse.leshan.server.send.SendListener;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import lwm2m.security.EndpointAuthorizer;

/** Forwards registration events and LwM2M Send data to Django. */
public class IngestForwarder implements RegistrationListener, SendListener {
    private static final Logger log = LoggerFactory.getLogger(IngestForwarder.class);

    private static final int FORBIDDEN = 403;
    static final String TRANSPORT_DOWNGRADE = "transport_downgrade";

    private final IngestClient ingest;
    private final ObjectMapper mapper;
    private final RegistrationStore registrations;

    public IngestForwarder(IngestClient ingest, ObjectMapper mapper) {
        this(ingest, mapper, null);
    }

    /** With a store, a plaintext registration that Django forbids is removed again. */
    public IngestForwarder(IngestClient ingest, ObjectMapper mapper, RegistrationStore registrations) {
        this.ingest = ingest;
        this.mapper = mapper;
        this.registrations = registrations;
    }

    /** A 403 for a wrong token must not evict devices; only Django's downgrade answer does. */
    boolean isDowngrade(String body) {
        try {
            return TRANSPORT_DOWNGRADE.equals(mapper.readTree(body).path("code").asText());
        } catch (Exception e) {
            return false;
        }
    }

    /** Django refuses plaintext traffic of an endpoint it has recorded as DTLS. */
    private void postOrEvict(String path, ObjectNode node, Registration registration) {
        String endpoint = registration.getEndpoint();
        boolean plaintext = EndpointAuthorizer.PLAINTEXT.equals(EndpointAuthorizer.transportSecurity(registration));
        ingest.post(path, node, endpoint, (status, body) -> {
            if (status != FORBIDDEN || !plaintext || registrations == null || !isDowngrade(body)) {
                return;
            }
            if (registrations.removeRegistration(registration.getId()) != null) {
                log.atWarn()
                        .addKeyValue("event", "security.registration_evicted")
                        .addKeyValue("device_id", endpoint)
                        .log("Removed plaintext registration of {}: endpoint requires DTLS", endpoint);
            }
        });
    }

    private ObjectNode registrationEvent(String endpoint, String event, Instant time) {
        ObjectNode node = mapper.createObjectNode();
        node.put("ep", endpoint);
        node.put("event", event);
        node.put("time", time.toString());
        return node;
    }

    /** Adds lifetime and binding mode, from which Django derives reachability. */
    static void putReachability(ObjectNode node, Registration registration) {
        Long lifetime = registration.getLifeTimeInSec();
        if (lifetime != null) {
            node.put("lifetime", lifetime);
        }
        EnumSet<BindingMode> bindings = registration.getBindingMode();
        String binding = bindings == null ? "" : BindingMode.toString(bindings);
        // LwM2M 1.1 signals queue mode with the Q parameter instead of the binding
        if (registration.usesQueueMode() && !binding.contains("Q")) {
            binding += "Q";
        }
        if (!binding.isEmpty()) {
            node.put("binding_mode", binding);
        }
    }

    @Override
    public void registered(Registration registration, Registration previousReg,
                           Collection<Observation> previousObservations) {
        String endpoint = registration.getEndpoint();
        log.atInfo()
                .addKeyValue("event", "device.registered")
                .addKeyValue("device_id", endpoint)
                .log("Device registered: {}", endpoint);
        ObjectNode node = registrationEvent(endpoint, "registered",
                registration.getRegistrationDate().toInstant());
        putReachability(node, registration);
        node.put("transport_security", EndpointAuthorizer.transportSecurity(registration));
        postOrEvict(IngestClient.REGISTRATION, node, registration);
    }

    @Override
    public void updated(RegistrationUpdate update, Registration updatedReg, Registration previousReg) {
        String endpoint = updatedReg.getEndpoint();
        log.atDebug()
                .addKeyValue("event", "device.updated")
                .addKeyValue("device_id", endpoint)
                .log("Device registration updated: {}", endpoint);
        ObjectNode node = registrationEvent(endpoint, "updated", updatedReg.getLastUpdate().toInstant());
        putReachability(node, updatedReg);
        node.put("transport_security", EndpointAuthorizer.transportSecurity(updatedReg));
        postOrEvict(IngestClient.REGISTRATION, node, updatedReg);
    }

    @Override
    public void unregistered(Registration registration, Collection<Observation> observations,
                             boolean expired, Registration newReg) {
        // A new registration replaces this one (reboot); registered() follows. Posting
        // both concurrently could leave Django with the stale "unregistered" last.
        if (newReg != null) {
            return;
        }
        String endpoint = registration.getEndpoint();
        log.atInfo()
                .addKeyValue("event", "device.unregistered")
                .addKeyValue("device_id", endpoint)
                .addKeyValue("expired", expired)
                .log("Device unregistered: {} (expired={})", endpoint, expired);
        ObjectNode node = registrationEvent(endpoint, "unregistered", Instant.now());
        node.put("expired", expired);
        node.put("transport_security", EndpointAuthorizer.transportSecurity(registration));
        ingest.post(IngestClient.REGISTRATION, node, endpoint);
    }

    @Override
    public void dataReceived(Registration registration, TimestampedLwM2mNodes data, SendRequest request) {
        String endpoint = registration.getEndpoint();
        log.atDebug()
                .addKeyValue("event", "device.send_received")
                .addKeyValue("device_id", endpoint)
                .log("LwM2M Send received from {}", endpoint);

        ArrayNode values = mapper.createArrayNode();
        for (Instant ts : data.getTimestamps()) {
            ObjectNode nodes = mapper.createObjectNode();
            Map<LwM2mPath, LwM2mNode> nodesAtTimestamp = data.getNodesAt(ts);
            if (nodesAtTimestamp != null) {
                for (Map.Entry<LwM2mPath, LwM2mNode> e : nodesAtTimestamp.entrySet()) {
                    nodes.set(e.getKey().toString(), mapper.valueToTree(e.getValue()));
                }
            }
            ObjectNode entry = mapper.createObjectNode();
            entry.set("nodes", nodes);
            values.addObject().set(ts == null ? "null" : ts.toString(), entry);
        }

        ObjectNode root = mapper.createObjectNode();
        root.put("ep", endpoint);
        root.put("transport_security", EndpointAuthorizer.transportSecurity(registration));
        root.set("val", values);
        postOrEvict(IngestClient.TIMESTAMPED, root, registration);
    }

    @Override
    public void onError(Registration registration, String errorMessage, Exception error) {
        String endpoint = registration.getEndpoint();
        log.atError()
                .addKeyValue("event", "device.send_error")
                .addKeyValue("device_id", endpoint)
                .setCause(error)
                .log("Unable to handle Send from {}: {}", endpoint, errorMessage);
    }
}
