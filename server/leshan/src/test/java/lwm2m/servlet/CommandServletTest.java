/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m.servlet;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.lang.reflect.Proxy;
import java.net.Inet4Address;
import java.net.InetSocketAddress;
import java.time.Instant;
import java.util.HashMap;
import java.util.Map;
import java.util.concurrent.atomic.AtomicInteger;

import jakarta.servlet.ServletOutputStream;
import jakarta.servlet.WriteListener;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;

import org.eclipse.leshan.core.ResponseCode;
import org.eclipse.leshan.core.endpoint.EndpointUri;
import org.eclipse.leshan.core.link.lwm2m.attributes.LwM2mAttributeSet;
import org.eclipse.leshan.core.link.lwm2m.attributes.LwM2mAttributes;
import org.eclipse.leshan.core.node.LwM2mPath;
import org.eclipse.leshan.core.node.LwM2mSingleResource;
import org.eclipse.leshan.core.observation.ObservationIdentifier;
import org.eclipse.leshan.core.observation.SingleObservation;
import org.eclipse.leshan.core.peer.IpPeer;
import org.eclipse.leshan.core.request.ContentFormat;
import org.eclipse.leshan.core.request.WriteAttributesRequest;
import org.eclipse.leshan.core.request.exception.InvalidRequestException;
import org.eclipse.leshan.core.response.CancelObservationResponse;
import org.eclipse.leshan.core.response.ExecuteResponse;
import org.eclipse.leshan.core.response.ObserveResponse;
import org.eclipse.leshan.core.response.ReadResponse;
import org.eclipse.leshan.core.response.WriteResponse;
import org.eclipse.leshan.server.LeshanServer;
import org.eclipse.leshan.server.LeshanServerBuilder;
import org.eclipse.leshan.server.registration.InMemoryRegistrationStore;
import org.eclipse.leshan.server.registration.Registration;
import org.eclipse.leshan.transport.californium.server.endpoint.CaliforniumServerEndpointsProvider;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.slf4j.LoggerFactory;
import org.slf4j.event.KeyValuePair;

import com.fasterxml.jackson.databind.ObjectMapper;

import ch.qos.logback.classic.Level;
import ch.qos.logback.classic.Logger;
import ch.qos.logback.classic.spi.ILoggingEvent;
import ch.qos.logback.core.read.ListAppender;

class CommandServletTest {
    private static final ObjectMapper MAPPER = new ObjectMapper();

    private static LwM2mAttributeSet attributes(String json) throws Exception {
        return CommandServlet.parseAttributes(MAPPER.readTree(json));
    }

    @Test
    void deviceSuccessIs200WithCoapCode() {
        CommandServlet.Result result = CommandServlet.result(WriteResponse.success(), 5);

        assertEquals(200, result.status());
        assertEquals(Map.of("status", "CHANGED", "code", "2.04"), result.body());
    }

    @Test
    void readSuccessContainsContent() {
        LwM2mSingleResource content = LwM2mSingleResource.newStringResource(0, "Zephyr");
        CommandServlet.Result result = CommandServlet.result(ReadResponse.success(content), 5);

        assertEquals(200, result.status());
        assertEquals("2.05", result.body().get("code"));
        assertEquals(content, result.body().get("content"));
        Instant.parse((String) result.body().get("received_at"));
    }

    @Test
    void deviceErrorIs502WithCoapCodeAndMessage() {
        assertEquals(Map.of("status", "METHOD_NOT_ALLOWED", "code", "4.05"),
                CommandServlet.result(WriteResponse.methodNotAllowed(), 5).body());

        CommandServlet.Result result = CommandServlet.result(ExecuteResponse.internalServerError("boom"), 5);
        assertEquals(502, result.status());
        assertEquals(Map.of("status", "INTERNAL_SERVER_ERROR", "code", "5.00", "error", "boom"), result.body());

        CommandServlet.Result notImplemented = CommandServlet.result(
                new ExecuteResponse(ResponseCode.fromCode(501), null), 5);
        assertEquals(502, notImplemented.status());
        assertEquals(Map.of("status", "NOT_IMPLEMENTED", "code", "5.01"), notImplemented.body());
        assertEquals("BAD_GATEWAY", CommandServlet.responseStatusName(ResponseCode.fromCode(502)));
        assertEquals("GATEWAY_TIMEOUT", CommandServlet.responseStatusName(ResponseCode.fromCode(504)));
        assertEquals("PROXYING_NOT_SUPPORTED", CommandServlet.responseStatusName(ResponseCode.fromCode(505)));
    }

    @Test
    void observeReturnsTheInitialValue() {
        LwM2mSingleResource content = LwM2mSingleResource.newFloatResource(5700, 21.5);
        SingleObservation observation = new SingleObservation(
                new ObservationIdentifier(new EndpointUri("coap", "localhost", 5683), new byte[] {1}),
                "id", new LwM2mPath("/3303/0/5700"), ContentFormat.CBOR, Map.of(), Map.of());
        CommandServlet.Result result = CommandServlet.result(
                new ObserveResponse(ResponseCode.CONTENT, content, null, null, observation, null), 5);

        assertEquals(200, result.status());
        assertEquals(content, result.body().get("content"));
        Instant.parse((String) result.body().get("received_at"));
    }

    @Test
    void answerWithoutAnObservationIs502() {
        LwM2mSingleResource content = LwM2mSingleResource.newFloatResource(5700, 21.5);

        assertEquals(502, CommandServlet.result(ObserveResponse.success(content), 5).status());
        assertEquals(502, CommandServlet.result(ObserveResponse.notFound(), 5).status());
        assertEquals(200, CommandServlet.result(CancelObservationResponse.success(content), 5).status());
    }

    @Test
    void stripsTheActionSuffix() {
        assertEquals("/3303/0/5700", CommandServlet.lwm2mPath("/3303/0/5700/observe", "/observe"));
        assertEquals("/3303/0", CommandServlet.lwm2mPath("/3303/0", ""));
        assertTrue(new LwM2mPath(CommandServlet.lwm2mPath("/observations", "/observations")).isRoot());
    }

    @Test
    void parsesAttributes() throws Exception {
        LwM2mAttributeSet set = attributes("{\"pmin\": 10, \"pmax\": 60, \"gt\": 25.5, \"lt\": -5, \"st\": null}");

        assertEquals(new WriteAttributesRequest("/3303/0/5700", new LwM2mAttributeSet(
                LwM2mAttributes.create(LwM2mAttributes.MINIMUM_PERIOD, Long.valueOf(10)),
                LwM2mAttributes.create(LwM2mAttributes.MAXIMUM_PERIOD, Long.valueOf(60)),
                LwM2mAttributes.create(LwM2mAttributes.GREATER_THAN, "25.5"),
                LwM2mAttributes.create(LwM2mAttributes.LESSER_THAN, "-5"),
                LwM2mAttributes.create(LwM2mAttributes.STEP))),
                new WriteAttributesRequest("/3303/0/5700", set));
    }

    @Test
    void valueAttributesNeedAResource() throws Exception {
        LwM2mAttributeSet set = attributes("{\"gt\": 25.5}");

        assertThrows(InvalidRequestException.class, () -> new WriteAttributesRequest("/3303/0", set));
    }

    @ParameterizedTest
    @ValueSource(strings = {"[]", "{}", "{\"pmin\": 1.5}", "{\"pmin\": \"1\"}", "{\"gt\": \"1\"}", "{\"epmin\": 1}"})
    void rejectsInvalidAttributes(String json) {
        assertThrows(IllegalArgumentException.class, () -> attributes(json));
    }

    @Test
    void noResponseIs504() {
        CommandServlet.Result result = CommandServlet.result(null, 2);

        assertEquals(504, result.status());
        assertEquals(Map.of("error", "no device response within 2 s"), result.body());
    }

    @Test
    void parsesFormatAndTimeout() {
        assertNull(CommandServlet.parseFormat(null));
        assertEquals(ContentFormat.CBOR, CommandServlet.parseFormat("cbor"));
        assertEquals(5, CommandServlet.parseTimeout(null));
        assertEquals(30, CommandServlet.parseTimeout("30"));
        assertThrows(IllegalArgumentException.class, () -> CommandServlet.parseFormat("XML"));
    }

    @ParameterizedTest
    @ValueSource(strings = {"0", "-1", "soon", ""})
    void rejectsInvalidTimeouts(String timeout) {
        assertThrows(IllegalArgumentException.class, () -> CommandServlet.parseTimeout(timeout));
    }

    @Test
    void deleteMissingObservationReturns404WithoutWarningOrRejectedEvent() throws Exception {
        InMemoryRegistrationStore store = new InMemoryRegistrationStore();
        Registration reg = new Registration.Builder("reg-1", "ep-1",
                new IpPeer(new InetSocketAddress(Inet4Address.getLoopbackAddress(), 5683)),
                new EndpointUri("coap", "localhost", 5683)).build();
        store.addRegistration(reg);
        LeshanServer server = new LeshanServerBuilder()
                .setEndpointsProviders(new CaliforniumServerEndpointsProvider.Builder().build())
                .setRegistrationStore(store)
                .build();

        Logger logger = (Logger) LoggerFactory.getLogger(CommandServlet.class);
        Level previousLevel = logger.getLevel();
        logger.setLevel(Level.DEBUG);
        ListAppender<ILoggingEvent> appender = new ListAppender<>();
        appender.start();
        logger.addAppender(appender);
        try {
            CommandServlet servlet = new CommandServlet(server, MAPPER);
            Map<String, Object> attrs = new HashMap<>();
            HttpServletRequest req = (HttpServletRequest) Proxy.newProxyInstance(
                    HttpServletRequest.class.getClassLoader(),
                    new Class<?>[] {HttpServletRequest.class},
                    (proxy, method, args) -> switch (method.getName()) {
                        case "getMethod" -> "DELETE";
                        case "getPathInfo" -> "/ep-1/5/0/observe";
                        case "getHeader", "getParameter" -> null;
                        case "getAttribute" -> attrs.get(args[0]);
                        case "setAttribute" -> {
                            attrs.put((String) args[0], args[1]);
                            yield null;
                        }
                        default -> null;
                    });
            AtomicInteger status = new AtomicInteger();
            ByteArrayOutputStream body = new ByteArrayOutputStream();
            ServletOutputStream out = new ServletOutputStream() {
                @Override
                public boolean isReady() {
                    return true;
                }

                @Override
                public void setWriteListener(WriteListener writeListener) {
                }

                @Override
                public void write(int b) throws IOException {
                    body.write(b);
                }
            };
            HttpServletResponse resp = (HttpServletResponse) Proxy.newProxyInstance(
                    HttpServletResponse.class.getClassLoader(),
                    new Class<?>[] {HttpServletResponse.class},
                    (proxy, method, args) -> switch (method.getName()) {
                        case "setStatus" -> {
                            status.set((Integer) args[0]);
                            yield null;
                        }
                        case "getOutputStream" -> out;
                        default -> null;
                    });

            servlet.service(req, resp);

            assertEquals(404, status.get());
            assertEquals(Map.of("error", "no observation of /5/0"),
                    MAPPER.readValue(body.toByteArray(), Map.class));
            assertFalse(appender.list.isEmpty());
            ILoggingEvent logged = appender.list.get(0);
            assertEquals(Level.DEBUG, logged.getLevel());
            Map<String, Object> kvps = new HashMap<>();
            if (logged.getKeyValuePairs() != null) {
                for (KeyValuePair kvp : logged.getKeyValuePairs()) {
                    kvps.put(kvp.key, kvp.value);
                }
            }
            assertEquals("observation.not_found", kvps.get("event"));
        } finally {
            logger.detachAppender(appender);
            logger.setLevel(previousLevel);
            server.destroy();
        }
    }
}
