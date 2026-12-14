package io.neocore.owner;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.security.KeyPairGenerator;
import java.security.KeyStore;
import java.security.PrivateKey;
import java.security.Signature;
import java.security.spec.ECGenParameterSpec;
import java.util.Arrays;
import java.util.UUID;
import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;
import org.json.JSONArray;
import org.json.JSONObject;

final class Link {
    static final String BIO = "biometric", VOICE = "voice";
    private static final String WRAP = "neo.storage.v1";
    final SharedPreferences prefs;

    Link(Context context) {
        prefs = context.getSharedPreferences("neo", Context.MODE_PRIVATE);
    }

    private static KeyStore keys() throws Exception {
        KeyStore store = KeyStore.getInstance("AndroidKeyStore");
        store.load(null);
        return store;
    }

    boolean paired() { return prefs.contains("device"); }
    boolean enrolled() { return prefs.contains("profile"); }

    void reset() throws Exception {
        prefs.edit().clear().commit();
        KeyStore store = keys();
        for (String alias : new String[]{BIO, VOICE, WRAP}) store.deleteEntry(alias);
    }

    private static String generate(String name, boolean biometric) throws Exception {
        KeyPairGenerator generator = KeyPairGenerator.getInstance("EC", "AndroidKeyStore");
        KeyGenParameterSpec.Builder spec = new KeyGenParameterSpec.Builder(name, KeyProperties.PURPOSE_SIGN)
                .setAlgorithmParameterSpec(new ECGenParameterSpec("secp256r1"))
                .setDigests(KeyProperties.DIGEST_SHA256);
        if (biometric) {
            spec.setUserAuthenticationRequired(true)
                    .setUserAuthenticationParameters(0, KeyProperties.AUTH_BIOMETRIC_STRONG)
                    .setInvalidatedByBiometricEnrollment(true);
        } else {
            spec.setUnlockedDeviceRequired(true);
        }
        generator.initialize(spec.build());
        return Proof.encode(generator.generateKeyPair().getPublic().getEncoded());
    }

    static Signature signer(String alias) throws Exception {
        Signature signature = Signature.getInstance("SHA256withECDSA");
        signature.initSign((PrivateKey) keys().getKey(alias, null));
        return signature;
    }

    static String sign(Signature signature, byte[] payload) throws Exception {
        signature.update(payload);
        return Proof.encode(signature.sign());
    }

    void save(String name, JSONObject value) throws Exception {
        Cipher box = Cipher.getInstance("AES/GCM/NoPadding");
        box.init(Cipher.ENCRYPT_MODE, (SecretKey) keys().getKey(WRAP, null));
        box.updateAAD(name.getBytes(StandardCharsets.UTF_8));
        byte[] ciphertext = box.doFinal(value.toString().getBytes(StandardCharsets.UTF_8));
        String wrapped = Proof.encode(box.getIV()) + "." + Proof.encode(ciphertext);
        if (!prefs.edit().putString(name, wrapped).commit()) throw new IOException();
    }

    JSONObject read(String name) throws Exception {
        String[] parts = prefs.getString(name, "").split("\\.");
        if (parts.length != 2) throw new SecurityException();
        Cipher box = Cipher.getInstance("AES/GCM/NoPadding");
        box.init(Cipher.DECRYPT_MODE, (SecretKey) keys().getKey(WRAP, null),
                new GCMParameterSpec(128, Proof.decode(parts[0])));
        box.updateAAD(name.getBytes(StandardCharsets.UTF_8));
        return new JSONObject(new String(box.doFinal(Proof.decode(parts[1])), StandardCharsets.UTF_8));
    }

    static JSONObject request(String action) throws Exception {
        return new JSONObject().put("action", action)
                .put("nonce", UUID.randomUUID().toString().replace("-", ""));
    }

    JSONObject prepare() throws Exception {
        if (paired()) throw new SecurityException();
        KeyGenerator kg = KeyGenerator.getInstance("AES", "AndroidKeyStore");
        kg.init(new KeyGenParameterSpec.Builder(WRAP, KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setKeySize(256).setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).build());
        kg.generateKey();
        return request("pair").put("transport", Proof.encode(Proof.bytes(32)))
                .put(BIO, generate(BIO, true)).put(VOICE, generate(VOICE, false));
    }

    static byte[] pairProof(JSONObject req) throws Exception {
        return ("NEO-PAIR-V1\n" + req.getString("nonce") + "\n" + req.getString("transport")
                + "\n" + req.getString(BIO) + "\n" + req.getString(VOICE)).getBytes(StandardCharsets.US_ASCII);
    }

    static String server(String input) {
        String value = input.trim();
        URI uri = URI.create(value.contains("://") ? value : "http://" + value);
        if (!("https".equals(uri.getScheme()) || "http".equals(uri.getScheme())) ||
                uri.getHost()==null || uri.getRawUserInfo()!=null || uri.getRawQuery()!=null ||
                uri.getFragment()!=null || !uri.getPath().matches("/?")) throw new IllegalArgumentException();
        return uri.getScheme() + "://" + uri.getRawAuthority();
    }

    void pair(String host, byte[] invitation, JSONObject req) throws Exception {
        JSONObject device = new JSONObject().put("server", host).put("transport", req.getString("transport"));
        try {
            if (!post(host, invitation, req).getBoolean("paired")) throw new SecurityException();
        } catch (IOException uncertain) {
            // Recover only if the server actually stored this new transport key.
            post(host, Proof.decode(device.getString("transport")), request("poll")).getJSONArray("pending");
        } finally {
            Arrays.fill(invitation, (byte)0);
        }
        save("device", device);
    }

    JSONObject send(JSONObject req) throws Exception {
        JSONObject device = read("device");
        return post(device.getString("server"), Proof.decode(device.getString("transport")), req);
    }

    JSONArray poll(String seen) throws Exception {
        return send(request("poll").put("seen",seen)).getJSONArray("pending");
    }

    JSONArray watch(String seen) throws Exception {
        return send(request("poll").put("seen",seen).put("watch",true)).getJSONArray("pending");
    }

    void changeServer(String host) throws Exception {
        JSONObject device=read("device");
        post(host, Proof.decode(device.getString("transport")), request("poll")).getJSONArray("pending");
        save("device",device.put("server",host));
    }

    private static JSONObject post(String host, byte[] secret, JSONObject req) throws Exception {
        byte[] body = new JSONObject().put("envelope", Proof.seal(secret, req.toString()))
                .toString().getBytes(StandardCharsets.UTF_8);
        HttpURLConnection conn = (HttpURLConnection) URI.create(server(host) +
                "/v1/approvals/mobile").toURL().openConnection();
        try {
            conn.setInstanceFollowRedirects(false);
            conn.setConnectTimeout(5000);
            conn.setReadTimeout(req.optBoolean("watch",false) ? 32000 :
                    "approve".equals(req.getString("action")) ? 90000 : 9000);
            conn.setRequestMethod("POST");
            conn.setRequestProperty("Content-Type","application/json");
            conn.setUseCaches(false);
            conn.setDoOutput(true);
            conn.setFixedLengthStreamingMode(body.length);
            try (OutputStream out=conn.getOutputStream()) { out.write(body); }
            int status = conn.getResponseCode();
            if (status==403) throw new SecurityException();
            if (status!=200) throw new IOException();
            ByteArrayOutputStream buffer = new ByteArrayOutputStream();
            try (InputStream in=conn.getInputStream()) {
                byte[] chunk = new byte[4096];
                for (int n; (n=in.read(chunk))!=-1;) {
                    if (buffer.size()+n>262144) throw new IOException();
                    buffer.write(chunk,0,n);
                }
            }
            String packet = new JSONObject(buffer.toString("UTF-8")).getString("envelope");
            JSONObject result = new JSONObject(Proof.open(secret, packet));
            if (!req.getString("nonce").equals(result.getString("nonce"))) throw new SecurityException();
            return result;
        } finally {
            conn.disconnect();
        }
    }

    static final class Proposal {
        final String ticket, challenge, digest, label, scope;
        final long until;

        Proposal(JSONObject row, long started) throws Exception {
            ticket = row.getString("ticket");
            challenge = row.getString("challenge");
            digest = row.getString("digest");
            label = row.getString("label");
            scope = row.getString("project") + "   /   " + row.getString("channel");
            until = started + row.getInt("ttl") * 1000L;
            Proof.phrase(challenge);
        }

        JSONObject decision(String method, Signature signer) throws Exception {
            if (android.os.SystemClock.elapsedRealtime() >= until) throw new SecurityException();
            JSONObject req = request(signer==null ? "decline" : "approve")
                    .put("ticket",ticket).put("challenge",challenge);
            if (signer!=null) req.put("method",method).put("proof",
                    sign(signer,Proof.proof(method,ticket,challenge,digest)));
            return req;
        }
    }
}
