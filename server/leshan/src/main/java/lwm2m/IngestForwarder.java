/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m;

import java.time.Instant;
import java.util.Collection;
import java.util.EnumSet;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.function.BiConsumer;

import org.eclipse.californium.core.coap.Message;
import org.eclipse.californium.elements.EndpointContext;
import org.eclipse.leshan.core.node.LwM2mNode;
import org.eclipse.leshan.core.node.LwM2mObjectInstance;
import org.eclipse.leshan.core.node.LwM2mPath;
import org.eclipse.leshan.core.node.LwM2mResource;
import org.eclipse.leshan.core.node.TimestampedLwM2mNode;
import org.eclipse.leshan.core.node.TimestampedLwM2mNodes;
import org.eclipse.leshan.core.observation.CompositeObservation;
import org.eclipse.leshan.core.observation.Observation;
import org.eclipse.leshan.core.observation.SingleObservation;
import org.eclipse.leshan.core.request.BindingMode;
import org.eclipse.leshan.core.request.SendRequest;
import org.eclipse.leshan.core.response.ObserveCompositeResponse;
import org.eclipse.leshan.core.response.ObserveResponse;
import org.eclipse.leshan.server.observation.ObservationListener;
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

/** Forwards registration events, LwM2M Send data and notifications to Django. */
public class IngestForwarder implements RegistrationListener, SendListener, ObservationListener {
    private static final Logger log = LoggerFactory.getLogger(IngestForwarder.class);

    private static final int FORBIDDEN = 403;
    private static final int FIRMWARE_UPDATE_OBJECT = 5;
    static final String TRANSPORT_DOWNGRADE = "transport_downgrade";

    private final IngestClient ingest;
    private final ObjectMapper mapper;
    private final RegistrationStore registrations;
    private final ConcurrentHashMap<String, Integer> lastPeerPorts = new ConcurrentHashMap<>();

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

    /** Firmware update reports skip the batch delay. */
    private void postValues(ObjectNode node, TimestampedLwM2mNodes data, Registration registration) {
        if (reportsFirmwareUpdate(data)) {
            ingest.post(IngestClient.TIMESTAMPED, node, registration.getEndpoint(), evictOnDowngrade(registration));
        } else {
            ingest.postTelemetry(node, registration.getEndpoint(), evictOnDowngrade(registration));
        }
    }

    static boolean reportsFirmwareUpdate(TimestampedLwM2mNodes data) {
        for (Instant ts : data.getTimestamps()) {
            Map<LwM2mPath, LwM2mNode> nodes = data.getNodesAt(ts);
            if (nodes != null && nodes.keySet().stream()
                    .anyMatch(path -> Integer.valueOf(FIRMWARE_UPDATE_OBJECT).equals(path.getObjectId()))) {
                return true;
            }
        }
        return false;
    }

    /** Django refuses plaintext traffic of an endpoint it has recorded as DTLS. */
    private BiConsumer<Integer, String> evictOnDowngrade(Registration registration) {
        String endpoint = registration.getEndpoint();
        boolean plaintext = EndpointAuthorizer.PLAINTEXT.equals(EndpointAuthorizer.transportSecurity(registration));
        return (status, body) -> {
            if (status != FORBIDDEN || !plaintext || registrations == null || !isDowngrade(body)) {
                return;
            }
            if (registrations.removeRegistration(registration.getId()) != null) {
                Integer port = peerPort(registration);
                if (port != null) {
                    lastPeerPorts.remove(endpoint, port);
                }
                log.atWarn()
                        .addKeyValue("event", "security.registration_evicted")
                        .addKeyValue("device_id", endpoint)
                        .log("Removed plaintext registration of {}: endpoint requires DTLS", endpoint);
            }
        };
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

    private static Integer peerPort(Registration registration) {
        return registration != null ? registration.getPort() : null;
    }

    private static Integer peerPort(Object coapMessage, Registration registration) {
        if (coapMessage instanceof Message msg) {
            EndpointContext ctx = msg.getSourceContext();
            if (ctx != null && ctx.getPeerAddress() != null) {
                return ctx.getPeerAddress().getPort();
            }
        }
        return peerPort(registration);
    }

    private void recordPeerPort(Registration registration, Integer newPort) {
        if (newPort == null) {
            return;
        }
        String endpoint = registration.getEndpoint();
        Integer oldPort = lastPeerPorts.put(endpoint, newPort);
        if (oldPort != null && !oldPort.equals(newPort)) {
            log.atInfo()
                    .addKeyValue("event", "device.peer_port_changed")
                    .addKeyValue("device_id", endpoint)
                    .addKeyValue("old_port", oldPort)
                    .addKeyValue("new_port", newPort)
                    .addKeyValue("transport_security", EndpointAuthorizer.transportSecurity(registration))
                    .log("Device {} peer UDP port changed: {} -> {}", endpoint, oldPort, newPort);
        }
    }

    @Override
    public void registered(Registration registration, Registration previousReg,
                           Collection<Observation> previousObservations) {
        String endpoint = registration.getEndpoint();
        boolean replacedExisting = previousReg != null;
        Integer port = peerPort(registration);
        var builder = log.atInfo()
                .addKeyValue("event", "device.registered")
                .addKeyValue("device_id", endpoint)
                .addKeyValue("replaced_existing", replacedExisting);
        if (port != null) {
            builder.addKeyValue("peer_port", port);
            lastPeerPorts.put(endpoint, port);
        }
        builder.log("Device registered: {} (replaced_existing={})", endpoint, replacedExisting);
        ObjectNode node = registrationEvent(endpoint, "registered",
                registration.getRegistrationDate().toInstant());
        putReachability(node, registration);
        node.put("transport_security", EndpointAuthorizer.transportSecurity(registration));
        ingest.post(IngestClient.REGISTRATION, node, endpoint, evictOnDowngrade(registration));
    }

    @Override
    public void updated(RegistrationUpdate update, Registration updatedReg, Registration previousReg) {
        String endpoint = updatedReg.getEndpoint();
        Integer port = update != null && update.getPort() != null ? update.getPort() : peerPort(updatedReg);
        var builder = log.atDebug()
                .addKeyValue("event", "device.updated")
                .addKeyValue("device_id", endpoint);
        if (port != null) {
            builder.addKeyValue("peer_port", port);
        }
        builder.log("Device registration updated: {}", endpoint);
        Integer prevPort = peerPort(previousReg);
        if (prevPort != null) {
            lastPeerPorts.putIfAbsent(endpoint, prevPort);
        }
        recordPeerPort(updatedReg, port);
        ObjectNode node = registrationEvent(endpoint, "updated", updatedReg.getLastUpdate().toInstant());
        putReachability(node, updatedReg);
        node.put("transport_security", EndpointAuthorizer.transportSecurity(updatedReg));
        ingest.post(IngestClient.REGISTRATION, node, endpoint, evictOnDowngrade(updatedReg));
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
        lastPeerPorts.remove(endpoint);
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
        recordPeerPort(registration, peerPort(request != null ? request.getCoapRequest() : null, registration));
        postValues(timestamped(registration, data), data, registration);
    }

    private ObjectNode timestamped(Registration registration, TimestampedLwM2mNodes data) {
        ArrayNode values = mapper.createArrayNode();
        Instant receivedAt = null;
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
            Instant stamp = ts;
            if (stamp == null) {
                if (receivedAt == null) {
                    receivedAt = Instant.now();
                }
                stamp = receivedAt;
            }
            values.addObject().set(stamp.toString(), entry);
        }

        ObjectNode root = mapper.createObjectNode();
        root.put("ep", registration.getEndpoint());
        root.put("transport_security", EndpointAuthorizer.transportSecurity(registration));
        root.set("val", values);
        return root;
    }

    ObjectNode notification(Registration registration, TimestampedLwM2mNodes data) {
        ObjectNode root = timestamped(registration, data);
        root.put("source", "observe");
        return root;
    }

    /** Django ingests resources only, so an object instance is split into its resources. */
    static TimestampedLwM2mNodes notifiedNodes(LwM2mPath path, ObserveResponse response) {
        List<TimestampedLwM2mNode> values = response.getTimestampedLwM2mNodes();
        if (values == null || values.isEmpty()) {
            TimestampedLwM2mNode value = response.getTimestampedLwM2mNode();
            values = List.of(value != null ? value : new TimestampedLwM2mNode(null, response.getContent()));
        }
        // Zephyr timestamps cached values in seconds, so two values can share a timestamp
        TimestampedLwM2mNodes.Builder nodes = TimestampedLwM2mNodes.builder().raiseExceptionOnDuplicate(false);
        for (TimestampedLwM2mNode value : values) {
            if (value.getNode() instanceof LwM2mObjectInstance instance) {
                for (LwM2mResource resource : instance.getResources().values()) {
                    nodes.put(value.getTimestamp(), path.append(resource.getId()), resource);
                }
            } else {
                nodes.put(value.getTimestamp(), path, value.getNode());
            }
        }
        return nodes.build();
    }

    @Override
    public void newObservation(Observation observation, Registration registration) {
        log.atInfo()
                .addKeyValue("event", "observation.created")
                .addKeyValue("device_id", registration.getEndpoint())
                .log("Observation created: {}", observation);
    }

    @Override
    public void cancelled(Observation observation) {
        Registration reg = registrations != null
                ? registrations.getRegistration(observation.getRegistrationId())
                : null;
        var builder = log.atInfo()
                .addKeyValue("event", "observation.cancelled");
        if (reg != null) {
            builder.addKeyValue("device_id", reg.getEndpoint());
        }
        builder.log("Observation cancelled: {}", observation);
    }

    @Override
    public void onResponse(SingleObservation observation, Registration registration, ObserveResponse response) {
        String endpoint = registration.getEndpoint();
        LwM2mPath path = observation.getPath();
        if (response.isFailure()) {
            log.atWarn()
                    .addKeyValue("event", "observation.failed")
                    .addKeyValue("device_id", endpoint)
                    .addKeyValue("path", path.toString())
                    .log("{} ended the observation of {}: {}", endpoint, path, response);
            // Removed here, so that Django sees it missing and observes again
            if (registrations != null) {
                registrations.removeObservation(registration.getId(), observation.getId());
            }
            return;
        }
        log.atDebug()
                .addKeyValue("event", "observation.notification")
                .addKeyValue("device_id", endpoint)
                .addKeyValue("path", path.toString())
                .log("Notification of {} received from {}", path, endpoint);
        recordPeerPort(registration, peerPort(response.getCoapResponse(), registration));
        TimestampedLwM2mNodes data = notifiedNodes(path, response);
        postValues(notification(registration, data), data, registration);
    }

    @Override
    public void onResponse(CompositeObservation observation, Registration registration,
                           ObserveCompositeResponse response) {
        // Django creates no composite observations
    }

    @Override
    public void onError(Observation observation, Registration registration, Exception error) {
        log.atError()
                .addKeyValue("event", "observation.failed")
                .addKeyValue("device_id", registration.getEndpoint())
                .setCause(error)
                .log("Unable to handle notification from {}: {}", registration.getEndpoint(), observation);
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
