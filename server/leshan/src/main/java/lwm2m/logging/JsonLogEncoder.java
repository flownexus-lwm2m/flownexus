/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m.logging;

import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.time.ZoneOffset;
import java.time.format.DateTimeFormatter;
import java.util.ArrayList;
import java.util.Collection;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.regex.Pattern;

import org.slf4j.event.KeyValuePair;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.ObjectMapper;

import ch.qos.logback.classic.Level;
import ch.qos.logback.classic.spi.ILoggingEvent;
import ch.qos.logback.classic.spi.IThrowableProxy;
import ch.qos.logback.classic.spi.ThrowableProxyUtil;
import ch.qos.logback.core.encoder.EncoderBase;

/** Emits single-line JSON matching the FlowNexus structured log envelope. */
public class JsonLogEncoder extends EncoderBase<ILoggingEvent> {
    private static final ObjectMapper MAPPER = new ObjectMapper();
    private static final DateTimeFormatter TS_FORMAT = DateTimeFormatter
            .ofPattern("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'")
            .withZone(ZoneOffset.UTC);
    private static final Pattern SAFE_EVENT = Pattern.compile("[^a-z0-9._-]+");
    private static final Set<String> PROTECTED_ENVELOPE_KEYS = Set.of(
            "ts", "level", "service", "category", "event", "msg", "logger");
    private static final List<String> SENSITIVE_KEYS = List.of(
            "password", "passwd", "secret", "token", "cookie",
            "authorization", "csrf", "private_key", "api_key", "sessionid");
    private static final Pattern AUTH_HEADER_PATTERN = Pattern.compile(
            "(?i)(authorization\\s*[:=]\\s*(?:bearer|basic|token)\\s+)\\S+");
    private static final Pattern SECRET_KV_PATTERN = Pattern.compile(
            "(?i)(['\"]?\\b(?:sessionid|csrftoken|password|passwd|secret_key|django_secret_key|"
                    + "api_key|access_token|refresh_token|token)\\b['\"]?\\s*[:=]\\s*['\"]?)([^'\"\\s;,}\\]]+)");
    private static final Pattern PEM_PRIVATE_KEY_PATTERN = Pattern.compile(
            "-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\\s\\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----");

    private String service = "leshan";

    public void setService(String service) {
        if (service != null && !service.isBlank()) {
            this.service = service;
        }
    }

    @Override
    public byte[] headerBytes() {
        return new byte[0];
    }

    @Override
    public byte[] encode(ILoggingEvent event) {
        Map<String, Object> record = new LinkedHashMap<>();
        record.put("ts", TS_FORMAT.format(Instant.ofEpochMilli(event.getTimeStamp())));
        record.put("level", normalizeLevel(event.getLevel()));
        record.put("service", service);

        String category = "ops";
        String eventName = null;
        Map<String, Object> extras = new LinkedHashMap<>();

        Map<String, String> mdc;
        try {
            mdc = event.getMDCPropertyMap();
        } catch (NullPointerException ignored) {
            mdc = null;
        }
        if (mdc != null) {
            for (Map.Entry<String, String> entry : mdc.entrySet()) {
                String key = entry.getKey();
                String val = entry.getValue();
                if (key == null || val == null || val.isEmpty() || PROTECTED_ENVELOPE_KEYS.contains(key)) {
                    continue;
                }
                extras.put(key, sanitizeValue(key, val));
            }
        }

        List<KeyValuePair> kvps = event.getKeyValuePairs();
        if (kvps != null) {
            for (KeyValuePair kvp : kvps) {
                if (kvp == null || kvp.key == null || kvp.value == null) {
                    continue;
                }
                if ("category".equals(kvp.key)) {
                    String candidate = String.valueOf(kvp.value);
                    if ("ops".equals(candidate) || "audit".equals(candidate)) {
                        category = candidate;
                    }
                } else if ("event".equals(kvp.key)) {
                    eventName = String.valueOf(kvp.value);
                } else if (!PROTECTED_ENVELOPE_KEYS.contains(kvp.key)) {
                    extras.put(kvp.key, sanitizeValue(kvp.key, kvp.value));
                }
            }
        }

        record.put("category", category);
        record.put("event", eventName != null ? eventName : defaultEvent(event.getLoggerName()));
        record.put("msg", redactMessage(event.getFormattedMessage()));
        record.put("logger", event.getLoggerName());
        record.putAll(extras);

        IThrowableProxy throwable = event.getThrowableProxy();
        if (throwable != null) {
            record.put("exception", redactMessage(ThrowableProxyUtil.asString(throwable)));
        }

        try {
            return (MAPPER.writeValueAsString(record) + "\n").getBytes(StandardCharsets.UTF_8);
        } catch (JsonProcessingException e) {
            return ("{\"level\":\"ERROR\",\"service\":\"" + service
                    + "\",\"category\":\"ops\",\"event\":\"logging.encode_failed\",\"msg\":\"Failed to encode log\"}\n")
                    .getBytes(StandardCharsets.UTF_8);
        }
    }

    @Override
    public byte[] footerBytes() {
        return new byte[0];
    }

    private static String normalizeLevel(Level level) {
        if (level == null) {
            return "INFO";
        }
        if (level.levelInt == Level.WARN_INT) {
            return "WARNING";
        }
        return level.levelStr;
    }

    private static String defaultEvent(String loggerName) {
        if (loggerName == null || loggerName.isBlank()) {
            return "leshan.log";
        }
        String sanitized = SAFE_EVENT.matcher(loggerName.toLowerCase(Locale.ROOT)).replaceAll("_");
        sanitized = sanitized.replaceAll("^[._]+|[._]+$", "");
        return (sanitized.isEmpty() ? "leshan" : sanitized) + ".log";
    }

    private static boolean isSensitiveKey(String key) {
        if (key == null) {
            return false;
        }
        String lowered = key.toLowerCase(Locale.ROOT);
        for (String sensitive : SENSITIVE_KEYS) {
            if (lowered.contains(sensitive)) {
                return true;
            }
        }
        return false;
    }

    private static Object sanitizeValue(String key, Object value) {
        if (isSensitiveKey(key)) {
            return "[REDACTED]";
        }
        if (value == null) {
            return null;
        }
        if (value instanceof byte[] bytes) {
            return "<bytes:" + bytes.length + ">";
        }
        if (value instanceof String str) {
            return redactMessage(str);
        }
        if (value instanceof Map<?, ?> map) {
            Map<String, Object> out = new LinkedHashMap<>();
            for (Map.Entry<?, ?> entry : map.entrySet()) {
                String k = String.valueOf(entry.getKey());
                out.put(k, sanitizeValue(k, entry.getValue()));
            }
            return out;
        }
        if (value instanceof Collection<?> col) {
            List<Object> out = new ArrayList<>(col.size());
            for (Object item : col) {
                out.add(sanitizeValue(null, item));
            }
            return out;
        }
        return value;
    }

    private static String redactMessage(String msg) {
        if (msg == null) {
            return "";
        }
        String out = AUTH_HEADER_PATTERN.matcher(msg).replaceAll("$1[REDACTED]");
        out = SECRET_KV_PATTERN.matcher(out).replaceAll("$1[REDACTED]");
        out = PEM_PRIVATE_KEY_PATTERN.matcher(out).replaceAll("[REDACTED PRIVATE KEY]");
        return out;
    }
}
