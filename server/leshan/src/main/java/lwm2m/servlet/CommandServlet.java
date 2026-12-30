/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 *
 * Parts of this code are based on the Leshan project
 * (https://www.eclipse.org/leshan/) licensed under the BSD 3-Clause License.
 */

package lwm2m.servlet;

import java.io.IOException;
import java.math.BigDecimal;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.function.Predicate;

import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServlet;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;

import org.eclipse.leshan.core.ResponseCode;
import org.eclipse.leshan.core.link.lwm2m.attributes.LwM2mAttribute;
import org.eclipse.leshan.core.link.lwm2m.attributes.LwM2mAttributeModel;
import org.eclipse.leshan.core.link.lwm2m.attributes.LwM2mAttributeSet;
import org.eclipse.leshan.core.link.lwm2m.attributes.LwM2mAttributes;
import org.eclipse.leshan.core.node.InvalidLwM2mPathException;
import org.eclipse.leshan.core.node.LwM2mPath;
import org.eclipse.leshan.core.node.LwM2mSingleResource;
import org.eclipse.leshan.core.node.codec.CodecException;
import org.eclipse.leshan.core.observation.SingleObservation;
import org.eclipse.leshan.core.request.CancelObservationRequest;
import org.eclipse.leshan.core.request.ContentFormat;
import org.eclipse.leshan.core.request.DownlinkDeviceManagementRequest;
import org.eclipse.leshan.core.request.ExecuteRequest;
import org.eclipse.leshan.core.request.ObserveRequest;
import org.eclipse.leshan.core.request.ReadRequest;
import org.eclipse.leshan.core.request.WriteAttributesRequest;
import org.eclipse.leshan.core.request.WriteRequest;
import org.eclipse.leshan.core.request.exception.ClientSleepingException;
import org.eclipse.leshan.core.request.exception.InvalidRequestException;
import org.eclipse.leshan.core.request.exception.InvalidResponseException;
import org.eclipse.leshan.core.request.exception.RequestCanceledException;
import org.eclipse.leshan.core.request.exception.RequestRejectedException;
import org.eclipse.leshan.core.response.CancelObservationResponse;
import org.eclipse.leshan.core.response.LwM2mResponse;
import org.eclipse.leshan.core.response.ObserveResponse;
import org.eclipse.leshan.core.response.ReadResponse;
import org.eclipse.leshan.server.LeshanServer;
import org.eclipse.leshan.server.registration.Registration;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;

import lwm2m.json.SingleResourceParser;
import lwm2m.logging.RequestId;
import lwm2m.security.EndpointAuthorizer;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.slf4j.MDC;

/**
 * Command API for Django: /api/clients/{endpoint}/{path}.
 *
 * GET reads a path, PUT writes a single resource, POST executes a resource.
 * The suffixes /observe, /attributes and /observations manage observations.
 * doc/source/reference/leshan_contract.rst describes the status codes.
 */
public class CommandServlet extends HttpServlet {
    private static final long serialVersionUID = 1L;
    private static final Logger log = LoggerFactory.getLogger(CommandServlet.class);
    private static final long DEFAULT_TIMEOUT_S = 5;
    private static final String START_NS_ATTR = "flownexus.startNs";
    private static final String OBSERVE = "/observe";
    private static final String ATTRIBUTES = "/attributes";
    private static final String OBSERVATIONS = "/observations";
    private static final Predicate<LwM2mPath> RESOURCE = path -> path.isResource() || path.isResourceInstance();
    private static final Predicate<LwM2mPath> OBSERVABLE = path -> path.isResource() || path.isObjectInstance();
    private static final Map<Integer, String> EXTRA_COAP_STATUS_NAMES = Map.of(
            501, "NOT_IMPLEMENTED",
            502, "BAD_GATEWAY",
            504, "GATEWAY_TIMEOUT",
            505, "PROXYING_NOT_SUPPORTED");

    private final transient LeshanServer server;
    private final transient ObjectMapper mapper;

    public CommandServlet(LeshanServer server, ObjectMapper mapper) {
        this.server = server;
        this.mapper = mapper;
    }

    private record Target(Registration registration, String path) {
    }

    @Override
    protected void service(HttpServletRequest req, HttpServletResponse resp) throws ServletException, IOException {
        String requestId = RequestId.resolveOrGenerate(req.getHeader(RequestId.HEADER));
        resp.setHeader(RequestId.HEADER, requestId);
        req.setAttribute(START_NS_ATTR, System.nanoTime());
        MDC.put("request_id", requestId);
        try {
            super.service(req, resp);
        } finally {
            MDC.remove("request_id");
            MDC.remove("device_id");
        }
    }

    @Override
    protected void doGet(HttpServletRequest req, HttpServletResponse resp) throws IOException {
        if (hasSuffix(req, OBSERVATIONS)) {
            Target target = target(req, resp, OBSERVATIONS, LwM2mPath::isRoot);
            if (target != null) {
                List<String> paths = observations(target.registration()).stream()
                        .map(observation -> observation.getPath().toString()).distinct().sorted().toList();
                logCommand(req, OBSERVATIONS, HttpServletResponse.SC_OK, null, "command.completed", "ok");
                respond(resp, HttpServletResponse.SC_OK, Map.of("observations", paths));
            }
            return;
        }
        Target target = target(req, resp, "", path -> true);
        if (target != null) {
            send(req, resp, target, format -> new ReadRequest(format, target.path()));
        }
    }

    @Override
    protected void doPut(HttpServletRequest req, HttpServletResponse resp) throws IOException {
        if (hasSuffix(req, ATTRIBUTES)) {
            putAttributes(req, resp);
            return;
        }
        Target target = target(req, resp, "", RESOURCE);
        if (target == null) {
            return;
        }
        LwM2mSingleResource node;
        try {
            node = SingleResourceParser.parse(mapper.readTree(req.getInputStream()));
        } catch (IOException | IllegalArgumentException e) {
            reject(req, resp, target.path(), HttpServletResponse.SC_BAD_REQUEST,
                    "command.rejected", "invalid resource: " + e.getMessage());
            return;
        }
        LwM2mPath path = new LwM2mPath(target.path());
        if (!path.isResource()) {
            reject(req, resp, target.path(), HttpServletResponse.SC_BAD_REQUEST,
                    "command.rejected", "only a single resource can be written");
            return;
        }
        if (node.getId() != path.getResourceId()) {
            reject(req, resp, target.path(), HttpServletResponse.SC_BAD_REQUEST, "command.rejected",
                    "resource id " + node.getId() + " does not match the path " + target.path());
            return;
        }
        send(req, resp, target,
                format -> new WriteRequest(WriteRequest.Mode.REPLACE, format, target.path(), node));
    }

    private void putAttributes(HttpServletRequest req, HttpServletResponse resp) throws IOException {
        Target target = target(req, resp, ATTRIBUTES, OBSERVABLE);
        if (target == null) {
            return;
        }
        LwM2mAttributeSet attributes;
        try {
            attributes = parseAttributes(mapper.readTree(req.getInputStream()));
        } catch (IOException | IllegalArgumentException e) {
            reject(req, resp, target.path(), HttpServletResponse.SC_BAD_REQUEST,
                    "command.rejected", "invalid attributes: " + e.getMessage());
            return;
        }
        send(req, resp, target, format -> new WriteAttributesRequest(target.path(), attributes));
    }

    @Override
    protected void doPost(HttpServletRequest req, HttpServletResponse resp) throws IOException {
        if (hasSuffix(req, OBSERVE)) {
            Target target = target(req, resp, OBSERVE, OBSERVABLE);
            if (target != null) {
                send(req, resp, target, format -> new ObserveRequest(format, target.path()));
            }
            return;
        }
        Target target = target(req, resp, "", RESOURCE);
        if (target != null) {
            String arguments = new String(req.getInputStream().readAllBytes(), StandardCharsets.UTF_8);
            send(req, resp, target,
                    format -> new ExecuteRequest(target.path(), arguments.isEmpty() ? null : arguments));
        }
    }

    /** Cancels on the device if it answers, and in Leshan in any case. */
    @Override
    protected void doDelete(HttpServletRequest req, HttpServletResponse resp) throws IOException {
        Target target = target(req, resp, OBSERVE, OBSERVABLE);
        if (target == null) {
            return;
        }
        SingleObservation observation = observations(target.registration()).stream()
                .filter(o -> o.getPath().toString().equals(target.path())).findFirst().orElse(null);
        if (observation == null) {
            log.atDebug()
                    .addKeyValue("event", "observation.not_found")
                    .addKeyValue("method", req.getMethod())
                    .addKeyValue("path", target.path())
                    .addKeyValue("status_code", HttpServletResponse.SC_NOT_FOUND)
                    .addKeyValue("duration_ms", durationMs(req))
                    .log("{} {} -> {} (no observation of {})",
                            req.getMethod(), target.path(), HttpServletResponse.SC_NOT_FOUND, target.path());
            respond(resp, HttpServletResponse.SC_NOT_FOUND, error("no observation of " + target.path()));
            return;
        }
        try {
            send(req, resp, target, format -> new CancelObservationRequest(observation));
        } finally {
            server.getObservationService().cancelObservations(target.registration(), target.path());
        }
    }

    private List<SingleObservation> observations(Registration registration) {
        return server.getObservationService().getObservations(registration).stream()
                .filter(SingleObservation.class::isInstance).map(SingleObservation.class::cast).toList();
    }

    private static boolean hasSuffix(HttpServletRequest req, String suffix) {
        return req.getPathInfo() != null && req.getPathInfo().endsWith(suffix);
    }

    /** Parse /{endpoint}/{path}{suffix} and look up the registration; respond and return null on error. */
    private Target target(HttpServletRequest req, HttpServletResponse resp, String suffix,
                          Predicate<LwM2mPath> allowed) throws IOException {
        String info = req.getPathInfo() == null ? "" : req.getPathInfo();
        int split = info.indexOf('/', 1);
        if (split < 0 || !info.endsWith(suffix)) {
            reject(req, resp, info, HttpServletResponse.SC_BAD_REQUEST,
                    "command.rejected", "expected /{endpoint}/{path}" + suffix);
            return null;
        }
        String endpoint = info.substring(1, split);
        String path = lwm2mPath(info.substring(split), suffix);
        MDC.put("device_id", endpoint);
        try {
            if (!allowed.test(new LwM2mPath(path))) {
                reject(req, resp, path, HttpServletResponse.SC_BAD_REQUEST, "command.rejected",
                        "path not allowed for " + req.getMethod() + " " + suffix + ": " + path);
                return null;
            }
        } catch (InvalidLwM2mPathException e) {
            reject(req, resp, path, HttpServletResponse.SC_BAD_REQUEST,
                    "command.rejected", "invalid path: " + path);
            return null;
        }
        Registration registration = server.getRegistrationService().getByEndpoint(endpoint);
        if (registration == null) {
            reject(req, resp, path, HttpServletResponse.SC_NOT_FOUND,
                    "command.deferred", "no registered client " + endpoint);
            return null;
        }
        String expected = req.getParameter("transport");
        if (expected != null && !EndpointAuthorizer.isTransport(expected)) {
            reject(req, resp, path, HttpServletResponse.SC_BAD_REQUEST,
                    "command.rejected", "unknown transport: " + expected);
            return null;
        }
        if (expected != null && !expected.equals(EndpointAuthorizer.transportSecurity(registration))) {
            reject(req, resp, path, HttpServletResponse.SC_NOT_FOUND,
                    "command.deferred", "no client " + endpoint + " registered over " + expected);
            return null;
        }
        return new Target(registration, path);
    }

    static String lwm2mPath(String path, String suffix) {
        String stripped = path.substring(0, path.length() - suffix.length());
        return stripped.isEmpty() ? "/" : stripped;
    }

    /** {"pmin", "pmax", "gt", "lt", "st"}; null removes an attribute on the device. */
    static LwM2mAttributeSet parseAttributes(JsonNode body) {
        if (body == null || !body.isObject() || body.isEmpty()) {
            throw new IllegalArgumentException("expected a JSON object with attributes");
        }
        List<LwM2mAttribute<?>> attributes = new ArrayList<>();
        for (Map.Entry<String, JsonNode> field : body.properties()) {
            attributes.add(switch (field.getKey()) {
                case "pmin" -> seconds(LwM2mAttributes.MINIMUM_PERIOD, field.getValue());
                case "pmax" -> seconds(LwM2mAttributes.MAXIMUM_PERIOD, field.getValue());
                case "gt" -> number(LwM2mAttributes.GREATER_THAN, field.getValue());
                case "lt" -> number(LwM2mAttributes.LESSER_THAN, field.getValue());
                case "st" -> number(LwM2mAttributes.STEP, field.getValue());
                default -> throw new IllegalArgumentException("unknown attribute " + field.getKey());
            });
        }
        return new LwM2mAttributeSet(attributes);
    }

    private static LwM2mAttribute<Long> seconds(LwM2mAttributeModel<Long> model, JsonNode value) {
        if (value.isNull()) {
            return LwM2mAttributes.create(model);
        }
        if (!value.isIntegralNumber() || !value.canConvertToLong()) {
            throw new IllegalArgumentException(model.getName() + " must be an integer");
        }
        return LwM2mAttributes.create(model, Long.valueOf(value.asLong()));
    }

    private static LwM2mAttribute<BigDecimal> number(LwM2mAttributeModel<BigDecimal> model, JsonNode value) {
        if (value.isNull()) {
            return LwM2mAttributes.create(model);
        }
        if (!value.isNumber()) {
            throw new IllegalArgumentException(model.getName() + " must be a number");
        }
        return LwM2mAttributes.create(model, value.decimalValue());
    }

    /** Builds the Leshan request inside send(), so that Leshan's validation errors become 400. */
    private interface RequestFactory {
        DownlinkDeviceManagementRequest<? extends LwM2mResponse> create(ContentFormat format);
    }

    private void send(HttpServletRequest req, HttpServletResponse resp, Target target,
                      RequestFactory factory) throws IOException {
        ContentFormat format;
        long timeout;
        try {
            format = parseFormat(req.getParameter("format"));
            timeout = parseTimeout(req.getParameter("timeout"));
        } catch (IllegalArgumentException e) {
            reject(req, resp, target.path(), HttpServletResponse.SC_BAD_REQUEST, "command.rejected", e.getMessage());
            return;
        }
        LwM2mResponse response;
        try {
            response = server.send(target.registration(), factory.create(format), timeout * 1000);
        } catch (InvalidRequestException | CodecException | IllegalArgumentException e) {
            reject(req, resp, target.path(), HttpServletResponse.SC_BAD_REQUEST,
                    "command.rejected", "invalid request: " + e.getMessage());
            return;
        } catch (ClientSleepingException | RequestRejectedException | RequestCanceledException e) {
            reject(req, resp, target.path(), HttpServletResponse.SC_SERVICE_UNAVAILABLE,
                    "command.deferred", e.getMessage());
            return;
        } catch (InvalidResponseException e) {
            reject(req, resp, target.path(), HttpServletResponse.SC_BAD_GATEWAY,
                    "command.rejected", "invalid device response: " + e.getMessage());
            return;
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            reject(req, resp, target.path(), HttpServletResponse.SC_SERVICE_UNAVAILABLE,
                    "command.deferred", "interrupted");
            return;
        }

        Result result = result(response, timeout);
        String coapCode = result.body().get("code") instanceof String c ? c : null;
        if (result.status() == HttpServletResponse.SC_OK) {
            logCommand(req, target.path(), result.status(), coapCode, "command.completed", "ok");
        } else if (result.status() == HttpServletResponse.SC_GATEWAY_TIMEOUT) {
            logCommand(req, target.path(), result.status(), coapCode, "command.timeout",
                    String.valueOf(result.body().get("error")));
        } else {
            logCommand(req, target.path(), result.status(), coapCode, "command.rejected",
                    String.valueOf(result.body()));
        }
        respond(resp, result.status(), result.body());
    }

    private void reject(HttpServletRequest req, HttpServletResponse resp, String path, int status,
                        String event, String message) throws IOException {
        logCommand(req, path, status, null, event, message);
        respond(resp, status, error(message));
    }

    private static double durationMs(HttpServletRequest req) {
        long startNs = req.getAttribute(START_NS_ATTR) instanceof Long v ? v : System.nanoTime();
        return Math.round((System.nanoTime() - startNs) / 10_000.0) / 100.0;
    }

    private static void logCommand(HttpServletRequest req, String path, int statusCode, String coapCode,
                                   String event, String detail) {
        double durationMs = durationMs(req);
        boolean warn = statusCode == HttpServletResponse.SC_BAD_REQUEST
                || (statusCode >= 500 && statusCode != HttpServletResponse.SC_SERVICE_UNAVAILABLE);
        var builder = warn ? log.atWarn() : log.atInfo();
        builder.addKeyValue("event", event)
                .addKeyValue("method", req.getMethod())
                .addKeyValue("path", path)
                .addKeyValue("status_code", statusCode)
                .addKeyValue("coap_code", coapCode)
                .addKeyValue("duration_ms", durationMs)
                .log("{} {} -> {} ({})", req.getMethod(), path, statusCode, detail);
    }

    static String responseStatusName(ResponseCode responseCode) {
        String name = responseCode.getName();
        if (!"UNKNOWN".equals(name)) {
            return name;
        }
        return EXTRA_COAP_STATUS_NAMES.getOrDefault(responseCode.getCode(), name);
    }

    record Result(int status, Map<String, Object> body) {
    }

    /** Map a device response, or null for no response within timeout, to the HTTP answer. */
    static Result result(LwM2mResponse response, long timeout) {
        if (response == null) {
            return new Result(HttpServletResponse.SC_GATEWAY_TIMEOUT,
                    error("no device response within " + timeout + " s"));
        }
        Map<String, Object> body = new LinkedHashMap<>();
        int code = response.getCode().getCode();
        body.put("status", responseStatusName(response.getCode()));
        body.put("code", String.format("%d.%02d", code / 100, code % 100));
        if (response instanceof ReadResponse read && read.getContent() != null) {
            body.put("content", read.getContent());
            if (response.isSuccess()) {
                body.put("received_at", Instant.now().toString());
            }
        }
        if (response instanceof ObserveResponse observe && !(response instanceof CancelObservationResponse)
                && response.isSuccess() && observe.getObservation() == null) {
            return new Result(HttpServletResponse.SC_BAD_GATEWAY, error("device answered without observing"));
        }
        if (response.isSuccess()) {
            return new Result(HttpServletResponse.SC_OK, body);
        }
        if (response.getErrorMessage() != null && !response.getErrorMessage().isEmpty()) {
            body.put("error", response.getErrorMessage());
        }
        return new Result(HttpServletResponse.SC_BAD_GATEWAY, body);
    }

    private static Map<String, Object> error(String message) {
        return Map.of("error", message == null ? "" : message);
    }

    static ContentFormat parseFormat(String name) {
        if (name == null) {
            return null;
        }
        ContentFormat format = ContentFormat.fromName(name.toUpperCase());
        if (format == null) {
            throw new IllegalArgumentException("unknown format: " + name);
        }
        return format;
    }

    static long parseTimeout(String value) {
        if (value == null) {
            return DEFAULT_TIMEOUT_S;
        }
        long timeout;
        try {
            timeout = Long.parseLong(value);
        } catch (NumberFormatException e) {
            timeout = 0;
        }
        if (timeout <= 0) {
            throw new IllegalArgumentException("timeout must be a positive number of seconds: " + value);
        }
        return timeout;
    }

    private void respond(HttpServletResponse resp, int status, Object body) throws IOException {
        resp.setStatus(status);
        resp.setContentType("application/json");
        resp.getOutputStream().write(mapper.writeValueAsBytes(body));
    }
}
