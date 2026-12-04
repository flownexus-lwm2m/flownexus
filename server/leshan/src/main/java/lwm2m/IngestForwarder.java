/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m;

import java.time.Instant;
import java.util.Collection;
import java.util.Map;

import org.eclipse.leshan.core.node.LwM2mNode;
import org.eclipse.leshan.core.node.LwM2mPath;
import org.eclipse.leshan.core.node.TimestampedLwM2mNodes;
import org.eclipse.leshan.core.observation.Observation;
import org.eclipse.leshan.core.request.SendRequest;
import org.eclipse.leshan.server.registration.Registration;
import org.eclipse.leshan.server.registration.RegistrationListener;
import org.eclipse.leshan.server.registration.RegistrationUpdate;
import org.eclipse.leshan.server.send.SendListener;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

/** Forwards registration events and LwM2M Send data to Django. */
public class IngestForwarder implements RegistrationListener, SendListener {
    private static final Logger log = LoggerFactory.getLogger(IngestForwarder.class);

    private final IngestClient ingest;
    private final ObjectMapper mapper;

    public IngestForwarder(IngestClient ingest, ObjectMapper mapper) {
        this.ingest = ingest;
        this.mapper = mapper;
    }

    private void registrationEvent(String endpoint, String event, Instant time, Boolean expired) {
        ObjectNode node = mapper.createObjectNode();
        node.put("ep", endpoint);
        node.put("event", event);
        node.put("time", time.toString());
        if (expired != null) {
            node.put("expired", expired);
        }
        ingest.post(IngestClient.REGISTRATION, node, endpoint);
    }

    @Override
    public void registered(Registration registration, Registration previousReg,
                           Collection<Observation> previousObservations) {
        String endpoint = registration.getEndpoint();
        log.atInfo()
                .addKeyValue("event", "device.registered")
                .addKeyValue("device_id", endpoint)
                .log("Device registered: {}", endpoint);
        registrationEvent(endpoint, "registered",
                registration.getRegistrationDate().toInstant(), null);
    }

    @Override
    public void updated(RegistrationUpdate update, Registration updatedReg, Registration previousReg) {
        String endpoint = updatedReg.getEndpoint();
        log.atDebug()
                .addKeyValue("event", "device.updated")
                .addKeyValue("device_id", endpoint)
                .log("Device registration updated: {}", endpoint);
        registrationEvent(endpoint, "updated", updatedReg.getLastUpdate().toInstant(), null);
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
        registrationEvent(endpoint, "unregistered", Instant.now(), expired);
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
        root.set("val", values);
        ingest.post(IngestClient.TIMESTAMPED, root, endpoint);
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
