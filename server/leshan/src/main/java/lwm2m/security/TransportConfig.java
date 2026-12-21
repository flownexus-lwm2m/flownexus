/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m.security;

import java.nio.file.Path;
import java.util.Locale;
import java.util.Map;

/** CoAP transport settings from the environment. DTLS on 5684/udp is always enabled. */
public record TransportConfig(Path pkiDir, boolean plaintextAllowed) {
    public static final String PKI_DIR_ENV = "FLOWNEXUS_PKI_DIR";
    public static final String ALLOW_PLAINTEXT_ENV = "FLOWNEXUS_ALLOW_PLAINTEXT_COAP";
    public static final String DEFAULT_PKI_DIR = "/etc/flownexus/pki";

    public static TransportConfig fromEnv(Map<String, String> env) {
        String dir = env.getOrDefault(PKI_DIR_ENV, "");
        return new TransportConfig(Path.of(dir.isBlank() ? DEFAULT_PKI_DIR : dir.trim()),
                parseBoolean(ALLOW_PLAINTEXT_ENV, env.get(ALLOW_PLAINTEXT_ENV)));
    }

    static boolean parseBoolean(String name, String raw) {
        if (raw == null || raw.isBlank()) {
            return false;
        }
        return switch (raw.trim().toLowerCase(Locale.ROOT)) {
            case "true", "1", "yes" -> true;
            case "false", "0", "no" -> false;
            default -> throw new IllegalArgumentException(name + " must be true or false, got '" + raw + "'");
        };
    }
}
