package io.neocore.owner;

import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.util.Arrays;
import java.util.HashSet;
import java.util.Set;
import java.util.Base64;
import javax.crypto.Cipher;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.SecretKeySpec;

/** Protocol and voice policy kept independent of Android for JVM tests. */
final class Proof {
    static final SecureRandom RNG = new SecureRandom();
    static final String PREFIX = "confirmo esta operación con el código";
    static final String[] WORDS = ("montaña ventana moneda planeta madera paloma molino naranja " +
            "guitarra camino tormenta camisa semilla castillo ballena pirata bandera domingo " +
            "caballo manzana palacio corona verano invierno mariposa tomate pelota chocolate " +
            "escuela diamante amigo elefante").split(" ");

    static byte[] bytes(int n) {
        byte[] b = new byte[n];
        RNG.nextBytes(b);
        return b;
    }

    static String encode(byte[] b) { return Base64.getUrlEncoder().encodeToString(b); }
    static byte[] decode(String s) { return Base64.getUrlDecoder().decode(s); }

    static byte[] proof(String method, String ticket, String challenge, String digest) {
        return ("NEO-MOBILE-V1\n" + method + "\n" + ticket + "\n" + challenge + "\n" + digest)
                .getBytes(StandardCharsets.US_ASCII);
    }

    static String seal(byte[] secret, String json) throws Exception {
        byte[] iv = bytes(12);
        Cipher c = Cipher.getInstance("AES/GCM/NoPadding");
        c.init(Cipher.ENCRYPT_MODE, new SecretKeySpec(secret, "AES"), new GCMParameterSpec(128, iv));
        c.updateAAD("neo.mobile.v1.request".getBytes(StandardCharsets.US_ASCII));
        byte[] data = json.getBytes(StandardCharsets.UTF_8);
        byte[] packet = Arrays.copyOf(iv, 12 + c.getOutputSize(data.length));
        c.doFinal(data, 0, data.length, packet, 12);
        return encode(packet);
    }

    static String open(byte[] secret, String response) throws Exception {
        byte[] data = decode(response);
        if (data.length < 28) throw new SecurityException();
        Cipher c = Cipher.getInstance("AES/GCM/NoPadding");
        c.init(Cipher.DECRYPT_MODE, new SecretKeySpec(secret, "AES"),
                new GCMParameterSpec(128, data, 0, 12));
        c.updateAAD("neo.mobile.v1.response".getBytes(StandardCharsets.US_ASCII));
        return new String(c.doFinal(data, 12, data.length - 12), StandardCharsets.UTF_8);
    }

    static String challenge() {
        StringBuilder s = new StringBuilder();
        while (s.length() < 4) {
            String digit = Integer.toString(RNG.nextInt(32), 32);
            if (s.indexOf(digit) < 0) s.append(digit);
        }
        return s.toString();
    }

    static String phrase(String challenge) {
        if (!challenge.matches("[0-9a-v]{4}")) throw new SecurityException();
        Set<Character> seen = new HashSet<>();
        StringBuilder s = new StringBuilder(PREFIX);
        for (char digit : challenge.toCharArray()) {
            if (!seen.add(digit)) throw new SecurityException();
            s.append(' ').append(WORDS[Character.digit(digit, 32)]);
        }
        return s.toString();
    }

    static double[] normalize(double[] vector) {
        if (vector.length != 256) throw new SecurityException();
        double sum = 0;
        for (double v : vector) sum += v*v;
        if (!Double.isFinite(sum) || sum <= 0) throw new SecurityException();
        double[] unit = new double[vector.length];
        for (int i=0; i<vector.length; i++) unit[i] = vector[i]/Math.sqrt(sum);
        return unit;
    }

    static boolean matches(double[] sample, double[][] references) {
        if (references.length != 3) return false;
        double[] u = normalize(sample);
        double total = 0;
        for (double[] reference : references) {
            double[] v = normalize(reference);
            double similarity = 0;
            for (int i=0; i<v.length; i++) similarity += u[i]*v[i];
            if (similarity < 0.75) return false;
            total += similarity;
        }
        // Conservative pilot setting. Not calibrated on the owner's microphone.
        return total / references.length >= 0.85;
    }
}
