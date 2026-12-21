/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m.security;

import java.net.InetSocketAddress;
import java.security.cert.CertificateParsingException;
import java.security.cert.X509Certificate;
import java.util.List;

import javax.naming.InvalidNameException;
import javax.naming.ldap.LdapName;
import javax.naming.ldap.Rdn;
import javax.security.auth.x500.X500Principal;

import org.eclipse.californium.scandium.dtls.AlertMessage;
import org.eclipse.californium.scandium.dtls.AlertMessage.AlertDescription;
import org.eclipse.californium.scandium.dtls.AlertMessage.AlertLevel;
import org.eclipse.californium.scandium.dtls.CertificateMessage;
import org.eclipse.californium.scandium.dtls.CertificateType;
import org.eclipse.californium.scandium.dtls.CertificateVerificationResult;
import org.eclipse.californium.scandium.dtls.ConnectionId;
import org.eclipse.californium.scandium.dtls.HandshakeException;
import org.eclipse.californium.scandium.dtls.x509.StaticCertificateVerifier;
import org.eclipse.californium.scandium.util.ServerNames;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

/**
 * Verifies device certificate chains against the deployment Root CA.
 * Scandium alone accepts a leaf without EKU; this verifier also requires
 * id-kp-clientAuth and exactly one subject CN, which Leshan compares with ep.
 */
public class ClientCertificateVerifier extends StaticCertificateVerifier {
    private static final Logger log = LoggerFactory.getLogger(ClientCertificateVerifier.class);
    static final String CLIENT_AUTH = "1.3.6.1.5.5.7.3.2";

    public ClientCertificateVerifier(X509Certificate[] trustAnchors) {
        super(requireAnchors(trustAnchors), null, List.of(CertificateType.X_509));
    }

    /** Scandium trusts every certificate if the array is empty. */
    private static X509Certificate[] requireAnchors(X509Certificate[] trustAnchors) {
        if (trustAnchors == null || trustAnchors.length == 0) {
            throw new IllegalArgumentException("at least one trust anchor is required");
        }
        return trustAnchors;
    }

    @Override
    public CertificateVerificationResult verifyCertificate(ConnectionId cid, ServerNames serverNames,
            InetSocketAddress remotePeer, boolean clientUsage, boolean verifySubject,
            boolean truncateCertificatePath, CertificateMessage message) {
        CertificateVerificationResult result = super.verifyCertificate(cid, serverNames, remotePeer, clientUsage,
                verifySubject, truncateCertificatePath, message);
        if (result.getException() != null) {
            log.atWarn()
                    .addKeyValue("event", "security.dtls_client_rejected")
                    .addKeyValue("peer", String.valueOf(remotePeer))
                    .log("Rejected DTLS client certificate from {}: {}", remotePeer,
                            result.getException().getMessage());
            return result;
        }
        String problem = message.isEmpty() ? "client certificate missing"
                : check((X509Certificate) message.getCertificateChain().getCertificates().get(0));
        if (problem == null) {
            return result;
        }
        log.atWarn()
                .addKeyValue("event", "security.dtls_client_rejected")
                .addKeyValue("peer", String.valueOf(remotePeer))
                .log("Rejected DTLS client certificate from {}: {}", remotePeer, problem);
        return new CertificateVerificationResult(cid, new HandshakeException(problem,
                new AlertMessage(AlertLevel.FATAL, AlertDescription.BAD_CERTIFICATE)));
    }

    static String check(X509Certificate leaf) {
        try {
            List<String> eku = leaf.getExtendedKeyUsage();
            if (eku == null || !eku.contains(CLIENT_AUTH)) {
                return "client certificate lacks clientAuth EKU";
            }
            if (leaf.getBasicConstraints() >= 0) {
                return "client certificate is a CA certificate";
            }
            // Leshan extracts the CN with a regex; a CN-only subject leaves no room for ambiguity.
            List<Rdn> rdns = new LdapName(leaf.getSubjectX500Principal().getName(X500Principal.RFC2253)).getRdns();
            if (rdns.size() != 1 || rdns.get(0).size() != 1 || !rdns.get(0).getType().equalsIgnoreCase("CN")
                    || !(rdns.get(0).getValue() instanceof String)) {
                return "client certificate subject must consist of exactly one CN";
            }
            if (!PemCredentials.isP256(leaf.getPublicKey())) {
                return "client certificate key is not ECDSA P-256";
            }
            return null;
        } catch (CertificateParsingException | InvalidNameException e) {
            return "client certificate unparsable: " + e.getMessage();
        }
    }
}
