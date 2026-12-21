/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m.security;

import org.eclipse.leshan.server.registration.Deregistration;
import org.eclipse.leshan.server.registration.InMemoryRegistrationStore;
import org.eclipse.leshan.server.registration.Registration;

/**
 * Refuses to replace a live DTLS registration with a plaintext one. EndpointAuthorizer
 * checks the same before the store write; this closes the race between the two.
 */
public class GuardedRegistrationStore extends InMemoryRegistrationStore {
    @Override
    public synchronized Deregistration addRegistration(Registration registration) {
        if (!registration.getClientTransportData().getIdentity().isSecure()) {
            Registration current = getRegistrationByEndpoint(registration.getEndpoint());
            if (current != null && current.isAlive()
                    && current.getClientTransportData().getIdentity().isSecure()) {
                throw new IllegalStateException(
                        "endpoint " + registration.getEndpoint() + " has a live DTLS registration");
            }
        }
        return super.addRegistration(registration);
    }
}
