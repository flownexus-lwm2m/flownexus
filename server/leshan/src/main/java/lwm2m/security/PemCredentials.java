/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m.security;

import java.io.IOException;
import java.math.BigInteger;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.GeneralSecurityException;
import java.security.Key;
import java.security.KeyFactory;
import java.security.PrivateKey;
import java.security.SecureRandom;
import java.security.Signature;
import java.security.cert.CertPathValidator;
import java.security.cert.CertificateFactory;
import java.security.cert.CertificateParsingException;
import java.security.cert.PKIXParameters;
import java.security.cert.TrustAnchor;
import java.security.cert.X509Certificate;
import java.security.interfaces.ECKey;
import java.security.interfaces.ECPrivateKey;
import java.security.spec.ECParameterSpec;
import java.security.spec.PKCS8EncodedKeySpec;
import java.util.Arrays;
import java.util.Base64;
import java.util.List;
import java.util.Set;
import java.util.stream.Collectors;

/** Loads the PEM files of the devtools/pki.py file format contract with the JDK only. */
public final class PemCredentials {
    static final String SERVER_AUTH = "1.3.6.1.5.5.7.3.1";
    private static final BigInteger P256_ORDER = new BigInteger(
            "FFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551", 16);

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
        if (!(key instanceof ECPrivateKey) || !isP256(key)) {
            throw new GeneralSecurityException(role + ".key is not an ECDSA P-256 key");
        }
        if (!matches(key, leaf)) {
            throw new GeneralSecurityException(role + ".key does not match the leaf of " + role + "-chain.pem");
        }
        List<String> eku = leafEku(leaf);
        if (eku == null || !eku.contains(SERVER_AUTH)) {
            throw new GeneralSecurityException(role + "-chain.pem leaf lacks the serverAuth EKU");
        }
        if (leaf.getBasicConstraints() >= 0) {
            throw new GeneralSecurityException(role + "-chain.pem leaf is a CA certificate");
        }
        try {
            validateChain(chain, roots);
        } catch (GeneralSecurityException e) {
            throw new GeneralSecurityException(role + "-chain.pem does not validate against ca-root.pem: "
                    + e.getMessage(), e);
        }
        return new Server(key, chain, roots);
    }

    /** PKIX validation of the whole chain (signatures, validity, CA constraints), without revocation. */
    static void validateChain(X509Certificate[] chain, X509Certificate[] roots) throws GeneralSecurityException {
        Set<TrustAnchor> anchors = Arrays.stream(roots).map(r -> new TrustAnchor(r, null))
                .collect(Collectors.toSet());
        PKIXParameters params = new PKIXParameters(anchors);
        params.setRevocationEnabled(false);
        CertPathValidator.getInstance("PKIX").validate(
                CertificateFactory.getInstance("X.509").generateCertPath(Arrays.asList(chain)), params);
    }

    static boolean isP256(Key key) {
        if (!(key instanceof ECKey ec)) {
            return false;
        }
        ECParameterSpec spec = ec.getParams();
        return spec.getCurve().getField().getFieldSize() == 256 && spec.getOrder().equals(P256_ORDER);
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
