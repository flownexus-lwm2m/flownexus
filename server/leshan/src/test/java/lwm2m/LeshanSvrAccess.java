/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m;

import java.net.InetSocketAddress;
import java.util.List;

import org.eclipse.leshan.core.model.ObjectModel;

import com.fasterxml.jackson.databind.ObjectMapper;
import org.eclipse.leshan.server.LeshanServer;
import org.eclipse.leshan.server.registration.InMemoryRegistrationStore;

import lwm2m.security.PemCredentials;
import lwm2m.security.TransportConfig;

/** Builds the production Leshan server on ephemeral loopback ports for tests in other packages. */
public final class LeshanSvrAccess {
    private LeshanSvrAccess() {
    }

    public static ObjectMapper mapper() {
        return LeshanSvr.createMapper();
    }

    public static LeshanServer create(IngestForwarder forwarder, List<ObjectModel> models,
            TransportConfig transport, PemCredentials.Server credentials, InMemoryRegistrationStore store) {
        return LeshanSvr.createLeshanServer(forwarder, models, LeshanSvr.DEFAULT_QUEUE_MODE_AWAKE_SECONDS,
                transport, credentials, store, new InetSocketAddress("127.0.0.1", 0),
                new InetSocketAddress("127.0.0.1", 0));
    }
}
