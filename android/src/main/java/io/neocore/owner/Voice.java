package io.neocore.owner;

import android.content.Context;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;

import com.k2fsa.sherpa.onnx.OnlineStream;
import com.k2fsa.sherpa.onnx.SpeakerEmbeddingExtractor;
import com.k2fsa.sherpa.onnx.SpeakerEmbeddingExtractorConfig;
import org.json.JSONArray;
import org.json.JSONObject;
import org.vosk.Model;
import org.vosk.Recognizer;

import java.io.File;
import java.io.FileOutputStream;
import java.text.Normalizer;
import java.util.Arrays;
import java.util.Locale;
import java.util.function.BooleanSupplier;
import java.util.zip.ZipEntry;
import java.util.zip.ZipInputStream;

final class Voice {
    private static final int RATE = 16000;
    private static final String MODEL = "vosk-model-small-es-0.42";
    static final class Retry extends Exception {
        Retry(String message) { super(message); }
    }

    private static Model language;
    private static SpeakerEmbeddingExtractor speaker;

    private static void prepare(Context context) throws Exception {
        File root = context.getNoBackupFilesDir();
        File dir = new File(root, MODEL);
        if (!dir.exists()) {
            File tmp = new File(root, "unpacking");
            String prefix = tmp.getCanonicalPath() + File.separator;
            try (ZipInputStream zip = new ZipInputStream(context.getAssets().open("es.zip"))) {
                byte[] chunk = new byte[32768];
                for (ZipEntry e; (e=zip.getNextEntry())!=null;) {
                    File dest = new File(tmp,e.getName());
                    if (!dest.getCanonicalPath().startsWith(prefix)) throw new SecurityException();
                    if (e.isDirectory()) continue;
                    dest.getParentFile().mkdirs();
                    try (FileOutputStream out = new FileOutputStream(dest)) {
                        for (int n; (n=zip.read(chunk))!=-1;) out.write(chunk,0,n);
                    }
                }
            }
            if (!new File(tmp, MODEL).renameTo(dir)) throw new java.io.IOException();
        }
        if (language==null) language = new Model(dir.getAbsolutePath());
        if (speaker==null) {
            SpeakerEmbeddingExtractorConfig cfg = new SpeakerEmbeddingExtractorConfig(
                    "speaker.onnx", 2, false, "cpu");
            speaker = new SpeakerEmbeddingExtractor(context.getAssets(),cfg);
        }
        if (speaker.dim()!=256) throw new SecurityException();
    }

    private static String clean(String s) {
        return Normalizer.normalize(s.toLowerCase(Locale.ROOT),Normalizer.Form.NFD)
                .replaceAll("\\p{M}+", "").trim().replaceAll("\\s+"," ");
    }

    private static void checkWords(short[] audio, int size, String code) throws Exception {
        JSONArray grammar = new JSONArray().put(Proof.PREFIX);
        for (String word : Proof.WORDS) grammar.put(word);
        grammar.put("no confirmo").put("no autorizo").put("cancelar").put("rechazo").put("[unk]");
        try (Recognizer rec = new Recognizer(language,RATE,grammar.toString())) {
            rec.setWords(true);
            rec.acceptWaveForm(audio,size);
            JSONObject result = new JSONObject(rec.getFinalResult());
            String text = clean(Proof.phrase(code));
            JSONArray words = result.optJSONArray("result");
            String[] expected = text.split(" ");
            if (!text.equals(clean(result.optString("text"))) || words==null || words.length()!=expected.length)
                throw new Retry("No entendí la frase completa. Lea también las cuatro palabras finales.");
            for (int i=0; i<expected.length; i++) {
                JSONObject word = words.getJSONObject(i);
                double confidence = word.getDouble("conf");
                if (!(confidence>=0.75 && confidence<=1) || !clean(word.getString("word")).equals(expected[i]))
                    throw new Retry("No he distinguido cada palabra. Pruebe más cerca del micrófono.");
            }
            if (words.getJSONObject(expected.length-1).getDouble("end") - words.getJSONObject(0).getDouble("start") < 4)
                throw new Retry("Lea la frase más despacio, durante al menos cuatro segundos.");
        }
    }

    static synchronized double[] read(Context context, String code, BooleanSupplier active,
                                      Runnable recording, Runnable checking) throws Exception {
        prepare(context);
        short[] pcm = new short[RATE*10];
        try {
            int size = record(pcm,active,recording);
            checking.run();
            if (!active.getAsBoolean()) throw new SecurityException();
            checkWords(pcm,size,code);
            float[] samples = new float[size];
            OnlineStream stream = speaker.createStream();
            try {
                for (int i=0; i<size; i++) samples[i] = pcm[i]/32768f;
                stream.acceptWaveform(samples,RATE);
                stream.inputFinished();
                if (!speaker.isReady(stream)) throw new Retry("Necesito una muestra más larga.");
                float[] features = speaker.compute(stream);
                double[] vector = new double[features.length];
                for (int i=0; i<vector.length; i++) vector[i]=features[i];
                return Proof.normalize(vector);
            } finally {
                Arrays.fill(samples,0f);
                stream.release();
            }
        } finally {
            Arrays.fill(pcm,(short)0);
        }
    }

    private static int record(short[] pcm, BooleanSupplier active, Runnable recording) throws Exception {
        if (!active.getAsBoolean()) throw new SecurityException();
        int buffer = AudioRecord.getMinBufferSize(RATE,AudioFormat.CHANNEL_IN_MONO,AudioFormat.ENCODING_PCM_16BIT);
        AudioRecord mic = new AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION,
                RATE,AudioFormat.CHANNEL_IN_MONO,AudioFormat.ENCODING_PCM_16BIT,Math.max(buffer,8192));
        try {
            mic.startRecording();
            if (mic.getRecordingState()!=AudioRecord.RECORDSTATE_RECORDING) throw new Retry("Micrófono ocupado.");
            recording.run();
            int size=0, lastSound=0;
            while (size<pcm.length) {
                if (!active.getAsBoolean()) throw new Retry("Grabación interrumpida.");
                int n=mic.read(pcm,size,Math.min(800,pcm.length-size));
                if (n<=0) throw new Retry("No he recibido audio.");
                double power=0;
                for (int i=size; i<size+n; i++) power+=(double)pcm[i]*pcm[i];
                size+=n;
                if (power/n>220*220) lastSound=size;
                if (lastSound>=RATE*4 && size-lastSound>RATE) break;
            }
            return size;
        } finally {
            mic.release();
        }
    }

    static boolean verify(double[] sample, JSONArray rows) throws Exception {
        if (rows.length()!=3) return false;
        double[][] references=new double[3][256];
        for (int i=0; i<3; i++) {
            JSONArray row=rows.getJSONArray(i);
            if (row.length()!=256) return false;
            for (int j=0; j<256; j++) references[i][j]=row.getDouble(j);
        }
        return Proof.matches(sample,references);
    }
}
