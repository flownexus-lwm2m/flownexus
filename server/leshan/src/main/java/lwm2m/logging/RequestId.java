/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m.logging;

import java.util.UUID;
import java.util.regex.Pattern;

/** Validates and generates X-Request-ID correlation identifiers. */
public final class RequestId {
    public static final String HEADER = "X-Request-ID";
    private static final Pattern VALID = Pattern.compile("^[A-Za-z0-9._-]{1,64}$");

    private RequestId() {
    }

    public static String generate() {
        return UUID.randomUUID().toString().replace("-", "");
    }

    public static String validate(String raw) {
        if (raw == null) {
            return null;
        }
        String candidate = raw.trim();
        return VALID.matcher(candidate).matches() ? candidate : null;
    }

    public static String resolveOrGenerate(String raw) {
        String valid = validate(raw);
        return valid != null ? valid : generate();
    }
}
