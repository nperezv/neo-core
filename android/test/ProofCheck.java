package io.neocore.owner;

import java.util.Arrays;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.Signature;
import java.security.spec.ECGenParameterSpec;

/** Run with -ea. Optional stdin mode exchanges synthetic JVM packets with the Python test. */
public class ProofCheck {
    public static void main(String[] args) throws Exception {
        assert Proof.phrase("0123").endsWith("montaña ventana moneda planeta");
        for (int i=0; i<200; i++) Proof.phrase(Proof.challenge());
        try { Proof.phrase("0000"); throw new AssertionError(); }
        catch (SecurityException expected) {}
        double[] a = new double[256], b = new double[256];
        a[0]=1;
        b[1]=1;
        assert Proof.matches(a,new double[][]{a,a,a});
        assert !Proof.matches(a,new double[][]{a,a,b});
        assert !Proof.matches(a,new double[][]{a,a});
        try { Proof.normalize(new double[256]); throw new AssertionError(); }
        catch (SecurityException expected) {}
        Arrays.fill(b,Double.NaN);
        try { Proof.normalize(b); throw new AssertionError(); }
        catch (SecurityException expected) {}
        if (args.length==0) return;
        java.io.BufferedReader in=new java.io.BufferedReader(new java.io.InputStreamReader(System.in,"UTF-8"));
        byte[] key=Proof.decode(in.readLine());
        System.out.println(Proof.seal(key,"{\"action\":\"poll\",\"nonce\":\"11111111111111111111111111111111\"}"));
        String response=Proof.open(key,in.readLine());
        if (!response.contains("pending")) throw new AssertionError();
        KeyPairGenerator gen=KeyPairGenerator.getInstance("EC");
        gen.initialize(new ECGenParameterSpec("secp256r1"));
        KeyPair pair=gen.generateKeyPair();
        Signature signer=Signature.getInstance("SHA256withECDSA");
        signer.initSign(pair.getPrivate());
        signer.update(Proof.proof("voice","test","0123","digest"));
        System.out.println(Proof.encode(pair.getPublic().getEncoded()));
        System.out.println(Proof.encode(signer.sign()));
    }
}
