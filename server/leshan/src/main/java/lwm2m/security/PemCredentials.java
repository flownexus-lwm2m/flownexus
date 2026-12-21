/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m.security;

import java.io.IOException;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.GeneralSecurityException;
import java.security.KeyFactory;
import java.security.PrivateKey;
import java.security.SecureRandom;
import java.security.Signature;
import java.security.cert.CertificateParsingException;
import java.security.cert.X509Certificate;
import java.security.cert.CertificateFactory;
import java.security.interfaces.ECPrivateKey;
import java.security.spec.PKCS8EncodedKeySpec;
import java.util.Base64;
import java.util.List;

/** Loads the PEM files of the devtools/pki.py file format contract with the JDK only. */
public final class PemCredentials {
    static final String SERVER_AUTH = "1.3.6.1.5.5.7.3.1";

    /** Server key, leaf-first chain, and the deployment Root CA that clients must chain to. */
    public record Server(PrivateKey key, X509Certificate[] chain, X509Certificate[] trustAnchors) {
    }

    private PemCredentials() {
    }

    public static PrivateKey loadEcPrivateKey(Path pkcs8Pem) throws IOException, GeneralSecurityException {
        String pem = Files.readString(pkcs8Pem);
        if (!pem.contains("-----BEGIN PRIVATE KEY-----")) {
            throw new GeneralSecurityException(pkcs8Pem + " is not an unencrypted PKCS#8 PEM private key");
        }
        String b64 = pem.replaceAll("-----(BEGIN|END) PRIVATE KEY-----", "").replaceAll("\\s", "");
        return KeyFactory.getInstance("EC").generatePrivate(new PKCS8EncodedKeySpec(Base64.getDecoder().decode(b64)));
    }

    public static X509Certificate[] loadCertificates(Path pem) throws IOException, GeneralSecurityException {
        try (InputStream in = Files.newInputStream(pem)) {
            X509Certificate[] certs = CertificateFactory.getInstance("X.509").generateCertificates(in)
                    .stream().map(X509Certificate.class::cast).toArray(X509Certificate[]::new);
            if (certs.length == 0) {
                throw new GeneralSecurityException("no certificate in " + pem);
            }
            return certs;
        }
    }

    /** Loads {@code <role>.key}, {@code <role>-chain.pem} and ca-root.pem and checks that they fit together. */
    public static Server loadServer(Path dir, String role) throws IOException, GeneralSecurityException {
        PrivateKey key = loadEcPrivateKey(dir.resolve(role + ".key"));
        X509Certificate[] chain = loadCertificates(dir.resolve(role + "-chain.pem"));
        X509Certificate[] roots = loadCertificates(dir.resolve("ca-root.pem"));
        X509Certificate leaf = chain[0];
        if (!(key instanceof ECPrivateKey) || !matches(key, leaf)) {
            throw new GeneralSecurityException(role + ".key does not match the leaf of " + role + "-chain.pem");
        }
        leaf.checkValidity();
        List<String> eku = leafEku(leaf);
        if (eku != null && !eku.contains(SERVER_AUTH)) {
            throw new GeneralSecurityException(role + "-chain.pem leaf lacks the serverAuth EKU");
        }
        X509Certificate top = chain[chain.length - 1];
        boolean anchored = false;
        for (X509Certificate root : roots) {
            try {
                top.verify(root.getPublicKey());
                anchored = true;
            } catch (GeneralSecurityException e) {
                // try the next anchor
            }
        }
        if (!anchored) {
            throw new GeneralSecurityException(role + "-chain.pem is not signed by ca-root.pem");
        }
        return new Server(key, chain, roots);
    }

    private static List<String> leafEku(X509Certificate leaf) throws GeneralSecurityException {
        try {
            return leaf.getExtendedKeyUsage();
        } catch (CertificateParsingException e) {
            throw new GeneralSecurityException("unparsable EKU: " + e.getMessage(), e);
        }
    }

    private static boolean matches(PrivateKey key, X509Certificate leaf) throws GeneralSecurityException {
        byte[] probe = new byte[32];
        new SecureRandom().nextBytes(probe);
        Signature sign = Signature.getInstance("SHA256withECDSA");
        sign.initSign(key);
        sign.update(probe);
        byte[] sig = sign.sign();
        Signature verify = Signature.getInstance("SHA256withECDSA");
        verify.initVerify(leaf.getPublicKey());
        verify.update(probe);
        return verify.verify(sig);
    }
}
