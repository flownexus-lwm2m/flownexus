/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m.logging;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.nio.charset.StandardCharsets;
import java.util.List;

import org.junit.jupiter.api.Test;
import org.slf4j.event.KeyValuePair;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;

import ch.qos.logback.classic.Level;
import ch.qos.logback.classic.Logger;
import ch.qos.logback.classic.LoggerContext;
import ch.qos.logback.classic.spi.LoggingEvent;

class JsonLogEncoderTest {
    private static final ObjectMapper MAPPER = new ObjectMapper();

    @Test
    void encodesEnvelopeAndKeyValuePairsAsSingleLineJson() throws Exception {
        JsonLogEncoder encoder = new JsonLogEncoder();
        encoder.start();

        LoggerContext ctx = new LoggerContext();
        Logger logger = ctx.getLogger("lwm2m.servlet.CommandServlet");
        LoggingEvent event = new LoggingEvent(
                Logger.FQCN, logger, Level.WARN, "Command failed for {}", null, new Object[]{"ep-1"});
        event.setKeyValuePairs(List.of(
                new KeyValuePair("event", "command.timeout"),
                new KeyValuePair("request_id", "req-abc123"),
                new KeyValuePair("device_id", "ep-1"),
                new KeyValuePair("duration_ms", 5002.5)));

        String line = new String(encoder.encode(event), StandardCharsets.UTF_8);
        assertTrue(line.endsWith("\n"));
        assertFalse(line.substring(0, line.length() - 1).contains("\n"));

        JsonNode json = MAPPER.readTree(line);
        assertTrue(json.get("ts").asText().endsWith("Z"));
        assertEquals("WARNING", json.get("level").asText());
        assertEquals("leshan", json.get("service").asText());
        assertEquals("ops", json.get("category").asText());
        assertEquals("command.timeout", json.get("event").asText());
        assertEquals("Command failed for ep-1", json.get("msg").asText());
        assertEquals("req-abc123", json.get("request_id").asText());
        assertEquals("ep-1", json.get("device_id").asText());
        assertEquals(5002.5, json.get("duration_ms").asDouble());
    }

    @Test
    void redactsSensitiveKeysAndBearerTokens() throws Exception {
        JsonLogEncoder encoder = new JsonLogEncoder();
        encoder.start();

        LoggerContext ctx = new LoggerContext();
        Logger logger = ctx.getLogger("lwm2m.IngestClient");
        LoggingEvent event = new LoggingEvent(
                Logger.FQCN, logger, Level.ERROR,
                "Failed with Authorization: Bearer super-secret-jwt X-Flownexus-Token: gw-tok-123 "
                        + "FLOWNEXUS_GATEWAY_TOKEN=gw-env-456 \"password\": \"pw999\" token=abc123",
                new IllegalStateException("bad state"),
                null);
        event.setKeyValuePairs(List.of(
                new KeyValuePair("api_token", "tok-999"),
                new KeyValuePair("password", "hunter2"),
                new KeyValuePair("payload", new byte[]{1, 2, 3}),
                new KeyValuePair("nested", java.util.Map.of("secret_key", "s3cr3t", "ok", "yes")),
                new KeyValuePair("ts", "spoofed"),
                new KeyValuePair("level", "spoofed")));

        JsonNode json = MAPPER.readTree(new String(encoder.encode(event), StandardCharsets.UTF_8));
        assertEquals("[REDACTED]", json.get("api_token").asText());
        assertEquals("[REDACTED]", json.get("password").asText());
        assertEquals("<bytes:3>", json.get("payload").asText());
        assertEquals("[REDACTED]", json.get("nested").get("secret_key").asText());
        assertEquals("yes", json.get("nested").get("ok").asText());
        assertEquals("ERROR", json.get("level").asText());
        assertNotEquals("spoofed", json.get("ts").asText());
        assertFalse(json.get("msg").asText().contains("super-secret-jwt"));
        assertFalse(json.get("msg").asText().contains("gw-tok-123"));
        assertFalse(json.get("msg").asText().contains("gw-env-456"));
        assertFalse(json.get("msg").asText().contains("pw999"));
        assertFalse(json.get("msg").asText().contains("abc123"));
        assertTrue(json.get("msg").asText().contains("[REDACTED]"));
        assertNotNull(json.get("exception"));
        assertTrue(json.get("exception").asText().contains("IllegalStateException"));
    }

    @Test
    void includesMdcFieldsAndAllowsKvpOverride() throws Exception {
        LoggerContext ctx = new LoggerContext();
        Logger logger = ctx.getLogger("lwm2m.servlet.CommandServlet");
        JsonLogEncoder encoder = new JsonLogEncoder();
        encoder.setContext(ctx);
        encoder.start();

        LoggingEvent event = new LoggingEvent(
                Logger.FQCN, logger, Level.INFO, "GET /3 -> 200 (ok)", null, null);
        event.setMDCPropertyMap(java.util.Map.of(
                "request_id", "mdc-req-1",
                "device_id", "ep-mdc",
                "level", "spoofed"));
        event.setKeyValuePairs(List.of(
                new KeyValuePair("event", "command.completed"),
                new KeyValuePair("device_id", "ep-override")));

        JsonNode json = MAPPER.readTree(new String(encoder.encode(event), StandardCharsets.UTF_8));
        assertEquals("mdc-req-1", json.get("request_id").asText());
        assertEquals("ep-override", json.get("device_id").asText());
        assertEquals("INFO", json.get("level").asText());
    }

    @Test
    void normalizesLogLevelWithoutDebugFallback() {
        assertEquals("WARN", LogLevelPropertyDefiner.normalize("WARNING"));
        assertEquals("WARN", LogLevelPropertyDefiner.normalize("warn"));
        assertEquals("DEBUG", LogLevelPropertyDefiner.normalize("debug"));
        assertEquals("ERROR", LogLevelPropertyDefiner.normalize("CRITICAL"));
        assertEquals("INFO", LogLevelPropertyDefiner.normalize("bogus"));
        assertEquals("INFO", LogLevelPropertyDefiner.normalize(null));
    }

    @Test
    void validatesAndGeneratesRequestIds() {
        assertEquals("req_123-abc.4", RequestId.validate("  req_123-abc.4  "));
        assertNull(RequestId.validate("bad\nid"));
        assertNull(RequestId.validate("has space"));
        assertNull(RequestId.validate(""));
        assertNull(RequestId.validate("a".repeat(65)));

        String generated = RequestId.resolveOrGenerate("invalid\r\nheader");
        assertNotNull(RequestId.validate(generated));
        assertNotEquals("invalid\r\nheader", generated);
    }
}
