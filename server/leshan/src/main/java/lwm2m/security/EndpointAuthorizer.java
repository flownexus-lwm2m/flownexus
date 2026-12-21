/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m.security;

import org.eclipse.leshan.core.endpoint.EndpointUri;
import org.eclipse.leshan.core.peer.LwM2mIdentity;
import org.eclipse.leshan.core.peer.LwM2mPeer;
import org.eclipse.leshan.core.peer.X509Identity;
import org.eclipse.leshan.core.request.DeregisterRequest;
import org.eclipse.leshan.core.request.RegisterRequest;
import org.eclipse.leshan.core.request.UpdateRequest;
import org.eclipse.leshan.core.request.UplinkRequest;
import org.eclipse.leshan.server.registration.Registration;
import org.eclipse.leshan.server.registration.RegistrationStore;
import org.eclipse.leshan.server.security.DefaultAuthorizer;
import org.eclipse.leshan.servers.security.Authorization;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

/**
 * CA-based trust without per-endpoint SecurityInfo: an X.509 peer may act for
 * endpoint ep only if its certificate CN equals ep verbatim. Plaintext peers
 * are allowed only when plaintext CoAP is enabled, and may not register an
 * endpoint that has a live DTLS registration. Django rejects plaintext
 * registrations of endpoints it has recorded as DTLS (persistent check).
 */
public class EndpointAuthorizer extends DefaultAuthorizer {
    public static final String DTLS_X509 = "dtls_x509";
    public static final String PLAINTEXT = "plaintext";

    private static final Logger log = LoggerFactory.getLogger(EndpointAuthorizer.class);

    private final RegistrationStore registrations;
    private final boolean plaintextAllowed;

    public EndpointAuthorizer(RegistrationStore registrations, boolean plaintextAllowed) {
        super(null);
        this.registrations = registrations;
        this.plaintextAllowed = plaintextAllowed;
    }

    @Override
    protected Authorization checkIdentity(UplinkRequest<?> request, Registration registration, LwM2mPeer sender,
            EndpointUri endpointUri) {
        if (!(request instanceof RegisterRequest || request instanceof UpdateRequest
                || request instanceof DeregisterRequest)) {
            // Send and other uplink requests must come from the registered identity.
            return super.checkIdentity(request, registration, sender, endpointUri);
        }
        String endpoint = registration.getEndpoint();
        LwM2mIdentity identity = sender.getIdentity();
        if (identity instanceof X509Identity x509) {
            if (x509.getX509CommonName().equals(endpoint)) {
                return Authorization.approved();
            }
            return declined(endpoint, sender, "certificate CN " + x509.getX509CommonName() + " does not match ep");
        }
        if (identity.isSecure()) {
            return declined(endpoint, sender, "only X.509 certificates are accepted");
        }
        if (!plaintextAllowed) {
            return declined(endpoint, sender, "plaintext CoAP is disabled");
        }
        if (request instanceof RegisterRequest) {
            Registration current = registrations.getRegistrationByEndpoint(endpoint);
            if (current != null && current.isAlive() && current.getClientTransportData().getIdentity().isSecure()) {
                return declined(endpoint, sender, "endpoint has a live DTLS registration");
            }
        }
        return Authorization.approved();
    }

    private static Authorization declined(String endpoint, LwM2mPeer sender, String reason) {
        log.atWarn()
                .addKeyValue("event", "security.registration_denied")
                .addKeyValue("device_id", endpoint)
                .addKeyValue("peer", String.valueOf(sender))
                .addKeyValue("reason", reason)
                .log("Denied registration request of {}: {}", endpoint, reason);
        return Authorization.declined();
    }

    public static boolean isTransport(String value) {
        return DTLS_X509.equals(value) || PLAINTEXT.equals(value);
    }

    public static String transportSecurity(Registration registration) {
        return registration.getClientTransportData().getIdentity() instanceof X509Identity ? DTLS_X509 : PLAINTEXT;
    }
}
