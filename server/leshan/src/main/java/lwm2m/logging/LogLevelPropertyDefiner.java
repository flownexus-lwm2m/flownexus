/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m.logging;

import java.util.Locale;

import ch.qos.logback.core.PropertyDefinerBase;

/**
 * Resolves LOG_LEVEL for Logback so WARNING maps to WARN and invalid values
 * default to INFO instead of Logback's default DEBUG fallback.
 */
public class LogLevelPropertyDefiner extends PropertyDefinerBase {
    @Override
    public String getPropertyValue() {
        String raw = System.getProperty("LOG_LEVEL");
        if (raw == null || raw.isBlank()) {
            raw = System.getenv("LOG_LEVEL");
        }
        return normalize(raw);
    }

    public static String normalize(String raw) {
        if (raw == null) {
            return "INFO";
        }
        return switch (raw.trim().toUpperCase(Locale.ROOT)) {
            case "TRACE" -> "TRACE";
            case "DEBUG" -> "DEBUG";
            case "INFO" -> "INFO";
            case "WARN", "WARNING" -> "WARN";
            case "ERROR", "CRITICAL" -> "ERROR";
            case "OFF" -> "OFF";
            default -> "INFO";
        };
    }
}
