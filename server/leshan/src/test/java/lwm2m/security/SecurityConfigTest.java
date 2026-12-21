/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m.security;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.nio.file.Files;
import java.nio.file.NoSuchFileException;
import java.nio.file.Path;
import java.security.GeneralSecurityException;
import java.security.cert.X509Certificate;
import java.util.Map;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

class SecurityConfigTest {
    static final Path PKI = DtlsRegistrationTest.PKI;

    @Test
    void transportDefaults() {
        TransportConfig cfg = TransportConfig.fromEnv(Map.of());
        assertEquals(Path.of("/etc/flownexus/pki"), cfg.pkiDir());
        assertFalse(cfg.plaintextAllowed());
    }

    @Test
    void transportParsesFlags() {
        assertTrue(TransportConfig.fromEnv(Map.of(TransportConfig.ALLOW_PLAINTEXT_ENV, " TRUE ")).plaintextAllowed());
        assertFalse(TransportConfig.fromEnv(Map.of(TransportConfig.ALLOW_PLAINTEXT_ENV, "false")).plaintextAllowed());
        assertEquals(Path.of("/x"), TransportConfig.fromEnv(Map.of(TransportConfig.PKI_DIR_ENV, "/x")).pkiDir());
        assertThrows(IllegalArgumentException.class,
                () -> TransportConfig.fromEnv(Map.of(TransportConfig.ALLOW_PLAINTEXT_ENV, "maybe")));
    }

    @Test
    void loadsServerCredentials() throws Exception {
        PemCredentials.Server server = PemCredentials.loadServer(PKI.resolve("server"), "leshan");
        assertEquals(2, server.chain().length);
        assertEquals(1, server.trustAnchors().length);
    }

    @Test
    void rejectsMismatchedKey(@TempDir Path dir) throws Exception {
        Path server = PKI.resolve("server");
        Files.copy(server.resolve("fw.key"), dir.resolve("leshan.key"));
        Files.copy(server.resolve("leshan-chain.pem"), dir.resolve("leshan-chain.pem"));
        Files.copy(server.resolve("ca-root.pem"), dir.resolve("ca-root.pem"));
        GeneralSecurityException e = assertThrows(GeneralSecurityException.class,
                () -> PemCredentials.loadServer(dir, "leshan"));
        assertTrue(e.getMessage().contains("does not match"));
    }

    @Test
    void rejectsForeignRoot(@TempDir Path dir) throws Exception {
        Path server = PKI.resolve("server");
        Files.copy(server.resolve("leshan.key"), dir.resolve("leshan.key"));
        Files.copy(server.resolve("leshan-chain.pem"), dir.resolve("leshan-chain.pem"));
        Files.copy(PKI.resolve("devices/untrusted-server/ca-root.pem"), dir.resolve("ca-root.pem"));
        assertThrows(GeneralSecurityException.class, () -> PemCredentials.loadServer(dir, "leshan"));
    }

    @Test
    void rejectsServerLeafWithoutServerAuth(@TempDir Path dir) throws Exception {
        Path device = PKI.resolve("devices/no-client-auth");
        Files.copy(device.resolve("device.key"), dir.resolve("leshan.key"));
        Files.copy(device.resolve("device-chain.pem"), dir.resolve("leshan-chain.pem"));
        Files.copy(PKI.resolve("server/ca-root.pem"), dir.resolve("ca-root.pem"));
        GeneralSecurityException e = assertThrows(GeneralSecurityException.class,
                () -> PemCredentials.loadServer(dir, "leshan"));
        assertTrue(e.getMessage().contains("serverAuth"));
    }

    @Test
    void rejectsMissingFiles(@TempDir Path dir) {
        assertThrows(NoSuchFileException.class, () -> PemCredentials.loadServer(dir, "leshan"));
    }

    @Test
    void clientCheckRequiresClientAuth() throws Exception {
        X509Certificate noEku = PemCredentials.loadCertificates(
                PKI.resolve("devices/no-client-auth/device-chain.pem"))[0];
        assertNotNull(ClientCertificateVerifier.check(noEku));
        X509Certificate ok = PemCredentials.loadCertificates(PKI.resolve("devices/e2e-dtls-1/device-chain.pem"))[0];
        assertNull(ClientCertificateVerifier.check(ok));
        X509Certificate server = PemCredentials.loadCertificates(PKI.resolve("server/leshan-chain.pem"))[0];
        assertNotNull(ClientCertificateVerifier.check(server));
    }
}
