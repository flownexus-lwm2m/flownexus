/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m.security;

import static org.junit.jupiter.api.Assertions.assertDoesNotThrow;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;

import java.net.InetSocketAddress;
import java.nio.file.Path;
import java.security.cert.X509Certificate;
import java.util.Arrays;

import org.eclipse.californium.scandium.dtls.CertificateMessage;
import org.eclipse.californium.scandium.dtls.ConnectionId;
import org.eclipse.leshan.core.endpoint.EndpointUri;
import org.eclipse.leshan.core.peer.IpPeer;
import org.eclipse.leshan.core.peer.X509Identity;
import org.eclipse.leshan.server.registration.Registration;
import org.junit.jupiter.api.Test;

/** Exercises the server-side chain check directly; a client may not send a chain the server did not ask for. */
class VerifierAndStoreTest {
    static final Path PKI = DtlsRegistrationTest.PKI;
    static final InetSocketAddress PEER = new InetSocketAddress("127.0.0.1", 40000);

    static Exception verify(String set) throws Exception {
        ClientCertificateVerifier verifier = new ClientCertificateVerifier(
                PemCredentials.loadCertificates(PKI.resolve("server/ca-root.pem")));
        CertificateMessage message = new CertificateMessage(Arrays.asList(
                PemCredentials.loadCertificates(PKI.resolve("devices/" + set + "/device-chain.pem"))));
        return verifier.verifyCertificate(new ConnectionId(new byte[] {1}), null, PEER, true, false, false, message)
                .getException();
    }

    @Test
    void acceptsDeploymentDevice() throws Exception {
        assertNull(verify("e2e-dtls-1"));
    }

    @Test
    void refusesEmptyTrustStore() {
        assertThrows(IllegalArgumentException.class,
                () -> new ClientCertificateVerifier(new X509Certificate[0]));
        assertThrows(IllegalArgumentException.class, () -> new ClientCertificateVerifier(null));
    }

    @Test
    void rejectsChainOfAnotherCa() throws Exception {
        assertNotNull(verify("untrusted-ca"));
    }

    @Test
    void rejectsDeviceWithoutClientAuth() throws Exception {
        assertNotNull(verify("no-client-auth"));
    }

    static Registration registration(String id, IpPeer peer) {
        return new Registration.Builder(id, "ep-1", peer, new EndpointUri("coap", "localhost", 5683))
                .lifeTimeInSec(300L).build();
    }

    @Test
    void storeRefusesPlaintextOverLiveDtls() {
        GuardedRegistrationStore store = new GuardedRegistrationStore();
        store.addRegistration(registration("dtls", new IpPeer(PEER, new X509Identity("ep-1"))));
        assertThrows(IllegalStateException.class,
                () -> store.addRegistration(registration("plain", new IpPeer(PEER))));
        assertDoesNotThrow(() -> store.addRegistration(
                registration("dtls-2", new IpPeer(PEER, new X509Identity("ep-1")))));
    }

    @Test
    void storeLetsDtlsReplacePlaintext() {
        GuardedRegistrationStore store = new GuardedRegistrationStore();
        store.addRegistration(registration("plain", new IpPeer(PEER)));
        assertDoesNotThrow(() -> store.addRegistration(
                registration("dtls", new IpPeer(PEER, new X509Identity("ep-1")))));
    }
}
