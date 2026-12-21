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
import org.eclipse.jetty.ee10.servlet.ServletContextHandler;
import org.eclipse.jetty.ee10.servlet.ServletHolder;
import org.eclipse.jetty.server.Server;
import org.eclipse.leshan.core.model.ObjectModel;
import org.eclipse.leshan.core.node.LwM2mNode;
import org.eclipse.leshan.core.node.TimestampedLwM2mNodes;
import org.eclipse.leshan.core.request.SendRequest;
import org.eclipse.leshan.server.LeshanServer;
import org.eclipse.leshan.server.LeshanServerBuilder;
import org.eclipse.leshan.server.model.StaticModelProvider;
import org.eclipse.leshan.server.queue.PresenceServiceImpl;
import org.eclipse.leshan.server.queue.StaticClientAwakeTimeProvider;
import org.eclipse.leshan.server.registration.Registration;
import org.eclipse.leshan.server.send.SendListener;
import org.eclipse.leshan.transport.californium.server.endpoint.CaliforniumServerEndpointsProvider;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.module.SimpleModule;

import lwm2m.json.JacksonLwM2mNodeSerializer;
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
    // Raise the CoAP block-wise reassembly limit from the Californium default
    // (8 KB) to 20 KB to support larger LwM2M Send payloads.
    private static final int MAX_RESOURCE_BODY_SIZE = 20480;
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
        try {
            queueModeAwakeSeconds = queueModeAwakeSeconds(System.getenv());
        } catch (IllegalArgumentException e) {
            log.atError()
                    .addKeyValue("event", "leshan.start_failed")
                    .log(e.getMessage());
            System.exit(1);
            return;
        }
        List<ObjectModel> models = loadModels();
        ObjectMapper mapper = createMapper();
        IngestClient ingest = new IngestClient(ingestUri, mapper, leshanToken);
        LeshanServer lwm2m = createLeshanServer(
                new IngestForwarder(ingest, mapper), models, queueModeAwakeSeconds);
        Server web = createWebServer(lwm2m, mapper);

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
                    .log("LwM2M server started, command API at {}, ingest at {}, queue mode awake {}s",
                            web.getURI(), ingestUri, queueModeAwakeSeconds);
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

    private static LeshanServer createLeshanServer(
            IngestForwarder forwarder, List<ObjectModel> models, int queueModeAwakeSeconds) {
        CaliforniumServerEndpointsProvider endpoints = new CaliforniumServerEndpointsProvider.Builder()
                .setConfiguration(cfg -> cfg.set(CoapConfig.MAX_RESOURCE_BODY_SIZE, MAX_RESOURCE_BODY_SIZE))
                .build();
        LeshanServerBuilder builder = new LeshanServerBuilder();
        builder.setEndpointsProviders(endpoints);
        builder.setObjectModelProvider(new StaticModelProvider(models));
        builder.setClientAwakeTimeProvider(
                new StaticClientAwakeTimeProvider(Math.multiplyExact(queueModeAwakeSeconds, 1000)));
        LeshanServer server = builder.build();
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
        return server;
    }

    private static Server createWebServer(LeshanServer lwm2m, ObjectMapper mapper) {
        Server server = new Server(new InetSocketAddress(HTTP_PORT));
        ServletContextHandler root = new ServletContextHandler("/");
        root.addServlet(new ServletHolder(new HealthServlet()), "/health");
        root.addServlet(new ServletHolder(new CommandServlet(lwm2m, mapper)), "/api/clients/*");
        server.setHandler(root);
        return server;
    }
}
