/* Copyright (c) 2024-2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 *
 * Parts of this code are based on the Leshan project
 * (https://www.eclipse.org/leshan/) licensed under the BSD 3-Clause License.
 */

package lwm2m;

import java.net.InetSocketAddress;
import java.util.List;
import java.util.Map;

import org.eclipse.californium.core.config.CoapConfig;
import org.eclipse.californium.elements.config.CertificateAuthenticationMode;
import org.eclipse.californium.scandium.config.DtlsConfig;
import org.eclipse.californium.scandium.config.DtlsConfig.DtlsRole;
import org.eclipse.californium.scandium.dtls.CertificateType;
import org.eclipse.californium.scandium.dtls.cipher.CipherSuite;
import org.eclipse.jetty.ee10.servlet.ServletContextHandler;
import org.eclipse.jetty.ee10.servlet.ServletHolder;
import org.eclipse.jetty.server.Server;
import org.eclipse.leshan.core.endpoint.Protocol;
import org.eclipse.leshan.core.model.ObjectModel;
import org.eclipse.leshan.core.node.LwM2mNode;
import org.eclipse.leshan.core.node.TimestampedLwM2mNodes;
import org.eclipse.leshan.core.request.SendRequest;
import org.eclipse.leshan.server.LeshanServer;
import org.eclipse.leshan.server.LeshanServerBuilder;
import org.eclipse.leshan.server.model.StaticModelProvider;
import org.eclipse.leshan.server.queue.PresenceServiceImpl;
import org.eclipse.leshan.server.queue.StaticClientAwakeTimeProvider;
import org.eclipse.leshan.server.registration.InMemoryRegistrationStore;
import org.eclipse.leshan.server.registration.Registration;
import org.eclipse.leshan.server.send.SendListener;
import org.eclipse.leshan.servers.security.SecurityInfo;
import org.eclipse.leshan.servers.security.SecurityStore;
import org.eclipse.leshan.core.peer.OscoreIdentity;
import org.eclipse.leshan.transport.californium.server.endpoint.CaliforniumServerEndpointsProvider;
import org.eclipse.leshan.transport.californium.server.endpoint.coap.CoapServerEndpointFactoryBuilder;
import org.eclipse.leshan.transport.californium.server.endpoint.coap.CoapServerProtocolProvider;
import org.eclipse.leshan.transport.californium.server.endpoint.coaps.CoapsServerEndpointFactoryBuilder;
import org.eclipse.leshan.transport.californium.server.endpoint.coaps.CoapsServerProtocolProvider;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.module.SimpleModule;

import lwm2m.json.JacksonLwM2mNodeSerializer;
import lwm2m.security.ClientCertificateVerifier;
import lwm2m.security.EndpointAuthorizer;
import lwm2m.security.GuardedRegistrationStore;
import lwm2m.security.PemCredentials;
import lwm2m.security.TransportConfig;
import lwm2m.servlet.CommandServlet;
import lwm2m.servlet.HealthServlet;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

/**
 * Leshan LwM2M server, the command API for Django on port 8080,
 * and the forwarder of device events to the Django ingest API.
 */
public class LeshanSvr {
    private static final Logger log = LoggerFactory.getLogger(LeshanSvr.class);
    private static final int HTTP_PORT = 8080;
    static final int COAP_PORT = 5683;
    static final int COAPS_PORT = 5684;
    static final int CID_LENGTH = 6;

    /** No per-endpoint security info: EndpointAuthorizer trusts the deployment CA. */
    static final SecurityStore CA_TRUST_ONLY = new SecurityStore() {
        @Override
        public SecurityInfo getByEndpoint(String endpoint) {
            return null;
        }

        @Override
        public SecurityInfo getByIdentity(String pskIdentity) {
            return null;
        }

        @Override
        public SecurityInfo getByOscoreIdentity(OscoreIdentity oscoreIdentity) {
            return null;
        }
    };
    // Raise the CoAP block-wise reassembly limit from the Californium default
    // (8 KB) to 20 KB to support larger LwM2M Send payloads.
    private static final int MAX_RESOURCE_BODY_SIZE = 20480;
    // The nRF9160 modem accepts DTLS datagrams up to 1 kB and no IP fragments.
    // The MTU includes the IP and UDP headers.
    private static final int DTLS_MTU = 1024;
    private static final int MAX_MESSAGE_PAYLOAD = 896;
    static final String QUEUE_MODE_AWAKE_ENV = "FLOWNEXUS_QUEUE_MODE_AWAKE_SECONDS";
    static final int DEFAULT_QUEUE_MODE_AWAKE_SECONDS = 93;
    static final int MAX_QUEUE_MODE_AWAKE_SECONDS = Integer.MAX_VALUE / 1000;

    public static void main(String[] args) {
        String ingestUri = System.getenv().getOrDefault("DATA_SENDER_URI", "http://0.0.0.0:8000");
        String rawToken = System.getenv("FLOWNEXUS_LESHAN_TOKEN");
        String leshanToken = rawToken == null ? "" : rawToken.trim();
        if (leshanToken.isEmpty()) {
            log.atError()
                    .addKeyValue("event", "leshan.start_failed")
                    .log("FLOWNEXUS_LESHAN_TOKEN must be set and non-empty");
            System.exit(1);
        }
        int queueModeAwakeSeconds;
        int httpPort;
        int coapPort;
        int coapsPort;
        TransportConfig transport;
        PemCredentials.Server credentials;
        try {
            queueModeAwakeSeconds = queueModeAwakeSeconds(System.getenv());
            httpPort = portFromEnv(System.getenv(), "FLOWNEXUS_HTTP_PORT", HTTP_PORT);
            coapPort = portFromEnv(System.getenv(), "FLOWNEXUS_COAP_PORT", COAP_PORT);
            coapsPort = portFromEnv(System.getenv(), "FLOWNEXUS_COAPS_PORT", COAPS_PORT);
            transport = TransportConfig.fromEnv(System.getenv());
            credentials = PemCredentials.loadServer(transport.pkiDir(), "leshan");
        } catch (IllegalArgumentException | java.io.IOException | java.security.GeneralSecurityException e) {
            log.atError()
                    .addKeyValue("event", "leshan.start_failed")
                    .log(e.getMessage());
            System.exit(1);
            return;
        }
        List<ObjectModel> models = loadModels();
        ObjectMapper mapper = createMapper();
        IngestClient ingest = new IngestClient(ingestUri, mapper, leshanToken);
        InMemoryRegistrationStore registrations = new GuardedRegistrationStore();
        LeshanServer lwm2m;
        try {
            lwm2m = createLeshanServer(new IngestForwarder(ingest, mapper, registrations), models,
                    queueModeAwakeSeconds, transport, credentials, registrations,
                    new InetSocketAddress(coapsPort), new InetSocketAddress(coapPort));
        } catch (IllegalStateException e) {
            log.atError()
                    .addKeyValue("event", "leshan.start_failed")
                    .setCause(e)
                    .log(e.getMessage());
            System.exit(1);
            return;
        }
        Server web = createWebServer(lwm2m, mapper, httpPort);

        Runtime.getRuntime().addShutdownHook(new Thread(() -> {
            try {
                web.stop();
            } catch (Exception e) {
                log.warn("Stopping web server failed", e);
            }
            lwm2m.destroy();
            ingest.stop();
        }));

        try {
            lwm2m.start();
            web.start();
            log.atInfo()
                    .addKeyValue("event", "leshan.started")
                    .addKeyValue("command_uri", String.valueOf(web.getURI()))
                    .addKeyValue("ingest_uri", ingestUri)
                    .addKeyValue("queue_mode_awake_seconds", queueModeAwakeSeconds)
                    .addKeyValue("coaps_uri", String.valueOf(lwm2m.getEndpoint(Protocol.COAPS).getURI()))
                    .addKeyValue("plaintext_coap", transport.plaintextAllowed())
                    .log("LwM2M server started (DTLS {}, plaintext CoAP {}), command API at {}, ingest at {}, "
                            + "queue mode awake {}s", lwm2m.getEndpoint(Protocol.COAPS).getURI(),
                            transport.plaintextAllowed() ? "enabled" : "disabled", web.getURI(), ingestUri,
                            queueModeAwakeSeconds);
        } catch (Exception e) {
            log.atError()
                    .addKeyValue("event", "leshan.start_failed")
                    .setCause(e)
                    .log("Unable to start Leshan");
            System.exit(1);
        }
    }

    private static List<ObjectModel> loadModels() {
        ModelLoader.Dirs dirs = ModelLoader.dirsFromEnv(System.getenv());
        try {
            List<ObjectModel> models = ModelLoader.load(dirs);
            log.atInfo()
                    .addKeyValue("event", "leshan.models_loaded")
                    .addKeyValue("object_count", models.size())
                    .addKeyValue("builtin_dir", String.valueOf(dirs.builtinDir()))
                    .addKeyValue("custom_dir", dirs.customDir() == null ? "" : dirs.customDir().toString())
                    .log("Loaded {} LwM2M object models", models.size());
            return models;
        } catch (ModelLoader.ModelLoadException e) {
            log.atError()
                    .addKeyValue("event", "leshan.start_failed")
                    .setCause(e)
                    .log("Unable to load LwM2M object models: {}", e.getMessage());
            System.exit(1);
            return List.of();
        }
    }

    static ObjectMapper createMapper() {
        SimpleModule module = new SimpleModule();
        module.addSerializer(LwM2mNode.class, new JacksonLwM2mNodeSerializer());
        return new ObjectMapper().registerModule(module);
    }

    static int queueModeAwakeSeconds(Map<String, String> env) {
        String raw = env.get(QUEUE_MODE_AWAKE_ENV);
        if (raw == null || raw.isBlank()) {
            return DEFAULT_QUEUE_MODE_AWAKE_SECONDS;
        }
        int parsed;
        try {
            parsed = Integer.parseInt(raw.trim());
        } catch (NumberFormatException e) {
            throw new IllegalArgumentException(
                    QUEUE_MODE_AWAKE_ENV + " must be a positive integer, got '" + raw + "'", e);
        }
        if (parsed < 1 || parsed > MAX_QUEUE_MODE_AWAKE_SECONDS) {
            throw new IllegalArgumentException(
                    QUEUE_MODE_AWAKE_ENV + " must be in [1, " + MAX_QUEUE_MODE_AWAKE_SECONDS
                            + "], got " + parsed);
        }
        return parsed;
    }

    static int portFromEnv(Map<String, String> env, String name, int defaultPort) {
        String raw = env.get(name);
        if (raw == null || raw.isBlank()) {
            return defaultPort;
        }
        int parsed;
        try {
            parsed = Integer.parseInt(raw.trim());
        } catch (NumberFormatException e) {
            throw new IllegalArgumentException(name + " must be a port number, got '" + raw + "'", e);
        }
        if (parsed < 1 || parsed > 65535) {
            throw new IllegalArgumentException(name + " must be in [1, 65535], got " + parsed);
        }
        return parsed;
    }

    static LeshanServer createLeshanServer(
            IngestForwarder forwarder, List<ObjectModel> models, int queueModeAwakeSeconds,
            TransportConfig transport, PemCredentials.Server credentials,
            InMemoryRegistrationStore registrations, InetSocketAddress coapsAddress,
            InetSocketAddress coapAddress) {
        CaliforniumServerEndpointsProvider.Builder endpoints = new CaliforniumServerEndpointsProvider.Builder(
                new CoapServerProtocolProvider(), new CoapsServerProtocolProvider());
        endpoints.setConfiguration(cfg -> {
            cfg.set(CoapConfig.MAX_RESOURCE_BODY_SIZE, MAX_RESOURCE_BODY_SIZE);
            cfg.set(CoapConfig.MAX_MESSAGE_SIZE, MAX_MESSAGE_PAYLOAD);
            cfg.set(DtlsConfig.DTLS_MAX_TRANSMISSION_UNIT, DTLS_MTU);
            cfg.setAsList(DtlsConfig.DTLS_CIPHER_SUITES,
                    CipherSuite.TLS_ECDHE_ECDSA_WITH_AES_128_CCM_8,
                    CipherSuite.TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256);
            cfg.set(DtlsConfig.DTLS_CONNECTION_ID_LENGTH, CID_LENGTH);
            cfg.set(DtlsConfig.DTLS_CLIENT_AUTHENTICATION_MODE, CertificateAuthenticationMode.NEEDED);
            cfg.setAsList(DtlsConfig.DTLS_CERTIFICATE_TYPES, CertificateType.X_509);
            // BOTH would require clientAuth in the server certificate.
            cfg.set(DtlsConfig.DTLS_ROLE, DtlsRole.SERVER_ONLY);
        });
        endpoints.addEndpoint(new CoapsServerEndpointFactoryBuilder()
                .setURI(coapsAddress)
                .setDtlsConnectorConfig(
                        dtls -> dtls.setCertificateVerifier(new ClientCertificateVerifier(credentials.trustAnchors())))
                .build());
        if (transport.plaintextAllowed()) {
            endpoints.addEndpoint(new CoapServerEndpointFactoryBuilder().setURI(coapAddress).build());
        }
        LeshanServerBuilder builder = new LeshanServerBuilder();
        builder.setEndpointsProviders(endpoints.build());
        builder.setRegistrationStore(registrations);
        // A Send over a DTLS CID session may arrive from a new NAT address; keep downlinks reachable.
        builder.setUpdateRegistrationOnSend(true);
        // The same for notifications; it also marks a Queue Mode client as awake.
        builder.setUpdateRegistrationOnNotification(true);
        builder.setSecurityStore(CA_TRUST_ONLY);
        builder.setAuthorizer(new EndpointAuthorizer(registrations, transport.plaintextAllowed()));
        builder.setPrivateKey(credentials.key());
        builder.setCertificateChain(credentials.chain());
        builder.setObjectModelProvider(new StaticModelProvider(models));
        builder.setClientAwakeTimeProvider(
                new StaticClientAwakeTimeProvider(Math.multiplyExact(queueModeAwakeSeconds, 1000)));
        LeshanServer server = builder.build();
        // An invalid DTLS configuration only logs a warning and drops the endpoint.
        if (server.getEndpoint(Protocol.COAPS) == null) {
            throw new IllegalStateException("DTLS endpoint on " + coapsAddress + " could not be created");
        }
        if (transport.plaintextAllowed() && server.getEndpoint(Protocol.COAP) == null) {
            throw new IllegalStateException("CoAP endpoint on " + coapAddress + " could not be created");
        }
        server.getRegistrationService().addListener(forwarder);
        if (server.getPresenceService() instanceof PresenceServiceImpl presence) {
            server.getSendService().addListener(new SendListener() {
                @Override
                public void dataReceived(
                        Registration registration, TimestampedLwM2mNodes data, SendRequest request) {
                    if (registration.usesQueueMode()) {
                        presence.setAwake(registration);
                    }
                }

                @Override
                public void onError(Registration registration, String errorMessage, Exception error) {
                }
            });
        } else {
            log.atWarn()
                    .addKeyValue("event", "leshan.presence_unsupported")
                    .log("PresenceService is not PresenceServiceImpl; LwM2M Send will not mark Queue Mode clients awake");
        }
        server.getSendService().addListener(forwarder);
        server.getObservationService().addListener(forwarder);
        return server;
    }

    private static Server createWebServer(LeshanServer lwm2m, ObjectMapper mapper, int httpPort) {
        Server server = new Server(new InetSocketAddress(httpPort));
        ServletContextHandler root = new ServletContextHandler("/");
        root.addServlet(new ServletHolder(new HealthServlet()), "/health");
        root.addServlet(new ServletHolder(new CommandServlet(lwm2m, mapper)), "/api/clients/*");
        server.setHandler(root);
        return server;
    }
}
