package io.neocore.owner;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.NotificationManager;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.hardware.biometrics.BiometricManager;
import android.hardware.biometrics.BiometricPrompt;
import android.os.Build;
import android.os.Bundle;
import android.os.CancellationSignal;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.text.InputType;
import android.view.View;
import android.view.WindowInsets;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import org.json.JSONArray;
import org.json.JSONObject;
import java.io.InputStream;
import java.security.Signature;
import java.util.concurrent.Executors;
import java.util.concurrent.ExecutorService;

public final class Main extends Activity {
    private static final int BG=0xff08131e, CARD=0xff102537, LINE=0xff22465a, WHITE=0xfff0f7ff,
            MINT=0xff65e3ce, DIM=0xffaec2d5, PINK=0xffffa69a;
    private static final int STRONG=BiometricManager.Authenticators.BIOMETRIC_STRONG;
    private final Handler ui=new Handler(Looper.getMainLooper());
    private final ExecutorService work=Executors.newSingleThreadExecutor();
    private LinearLayout body;
    private ScrollView scroll;
    private TextView status, info;
    private EditText address, invitation;
    private Link link;
    private Link.Proposal proposal;
    private JSONArray samples;
    private String phraseCode;
    private String message="";
    private boolean busy, polling, online;
    private boolean requestedAlerts;
    private volatile boolean active;
    private volatile int generation;
    private CancellationSignal cancel;

    private int px(int dp) { return Math.round(getResources().getDisplayMetrics().density*dp); }
    private GradientDrawable fill(int color) {
        GradientDrawable bg=new GradientDrawable();
        bg.setColor(color);
        bg.setCornerRadius(px(16));
        if (color==CARD) bg.setStroke(px(1),LINE);
        return bg;
    }
    private void add(View v,int top) {
        LinearLayout.LayoutParams lp=new LinearLayout.LayoutParams(-1,-2);
        lp.topMargin=px(top);
        body.addView(v,lp);
    }
    private TextView text(String value,int sp,int color,int top) {
        TextView t=new TextView(this);
        t.setText(value);
        t.setTextColor(color);
        t.setTextSize(sp);
        t.setLineSpacing(px(2),1);
        if (sp>=24) t.setTypeface(Typeface.DEFAULT_BOLD);
        if (sp==12) {
            t.setLetterSpacing(0.10f);
            t.setTypeface(Typeface.MONOSPACE);
        }
        add(t,top);
        return t;
    }
    private TextView card(String value,int color) {
        TextView t=text(value,18,color,14);
        t.setBackground(fill(CARD));
        t.setPadding(px(18),px(16),px(18),px(16));
        return t;
    }
    private void button(String value,int color,Runnable onClick) {
        Button b=new Button(this);
        b.setAllCaps(false);
        b.setText(value);
        b.setTextSize(16);
        b.setMinHeight(px(54));
        b.setBackground(fill(color==MINT ? MINT : CARD));
        b.setTextColor(color==MINT ? BG : color);
        b.setOnClickListener(v->{ if (!busy && active) onClick.run(); });
        add(b,12);
    }
    private EditText input(String hint,boolean secret) {
        EditText t=new EditText(this);
        t.setHint(hint);
        t.setHintTextColor(DIM);
        t.setTextColor(WHITE);
        t.setSingleLine(true);
        t.setSaveEnabled(false);
        t.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
        t.setInputType(InputType.TYPE_CLASS_TEXT | (secret ? InputType.TYPE_TEXT_VARIATION_PASSWORD :
                InputType.TYPE_TEXT_VARIATION_URI));
        t.setBackground(fill(CARD));
        t.setPadding(px(16),px(15),px(16),px(15));
        add(t,12);
        return t;
    }

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        getWindow().setStatusBarColor(BG);
        getWindow().setNavigationBarColor(BG);
        link=new Link(this);
        scroll=new ScrollView(this);
        scroll.setBackgroundColor(BG);
        body=new LinearLayout(this);
        body.setPadding(px(22),px(28),px(22),px(32));
        body.setOrientation(LinearLayout.VERTICAL);
        scroll.addView(body);
        scroll.setOnApplyWindowInsetsListener((view,insets)->{
            android.graphics.Insets p=insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.ime());
            view.setPadding(p.left,p.top,p.right,p.bottom);
            return insets;
        });
        setContentView(scroll);
        render();
    }

    private void render() {
        body.removeAllViews();
        text("N E O     /     M A R K   II",12,MINT,0);
        status=text("",14,DIM,8);
        info=text(message,16,WHITE,12);
        info.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        info.setVisibility(message.isEmpty()?View.GONE:View.VISIBLE);
        if (!link.paired()) {
            text("Vincular este móvil",27,WHITE,26);
            text("Conéctese a la red de casa e introduzca el código de un solo uso generado en el servidor.",16,DIM,10);
            address=input("Servidor con puerto",false);
            try (InputStream in=getAssets().open("server.txt")) {
                byte[] buf=new byte[300];
                int n=in.read(buf);
                if (n>0) address.setText(new String(buf,0,n,"UTF-8").trim());
            } catch (Exception ignored) {}
            invitation=input("Código privado",true);
            button("Vincular con biometría",MINT,this::pair);
            text("Android verificará su identidad. Cualquier biometría fuerte registrada en este teléfono puede autorizar.",14,DIM,16);
        } else if (samples!=null) {
            text(samples.length()==3 ? "Comprobar mi voz" : "Registrar mi voz",26,WHITE,20);
            text("LECTURA   "+(samples.length()+1)+" / 4",12,MINT,14);
            cue(phraseCode);
            button("Leer en voz alta",MINT,()->record(null));
            button("Cancelar registro",DIM,()->{samples=null;message="";render();});
        } else if (proposal!=null) {
            final Link.Proposal p=proposal;
            text("¿Lo autorizo, señor?",26,WHITE,20);
            text(p.scope,15,DIM,8);
            card(p.label,WHITE);
            button("Autorizar con huella",MINT,()->biometric("Autorizar esta operación",s->submit(p,Link.BIO,s)));
            button("Rechazar",PINK,()->submit(p,null,null));
            if (link.enrolled()) {
                cue(p.challenge);
                boolean locked=p.ticket.equals(link.prefs.getString("failedTicket","")) &&
                        link.prefs.getInt("failures",0)>=3;
                if (locked) text("Se agotaron los intentos de voz para esta solicitud.",15,PINK,14);
                else button("Autorizar con mi voz",WHITE,()->record(p));
            } else text("El registro de voz estará disponible cuando no haya solicitudes pendientes.",14,DIM,16);
        } else {
            text("Autorizaciones",28,WHITE,26);
            card("Sin solicitudes pendientes",DIM);
            text("IDENTIDAD",12,MINT,32);
            text("Biometría de Android vinculada",17,WHITE,10);
            if (!link.enrolled()) {
                text("Cuatro lecturas en un lugar tranquilo. Su perfil vocal se guarda cifrado en este teléfono.",15,DIM,8);
                button("Registrar mi voz",MINT,this::enroll);
            } else {
                text("Perfil de voz activo en este móvil",15,DIM,6);
                button("Eliminar perfil de voz",DIM,()->biometric("Eliminar el perfil vocal",s->{
                    Link.sign(s,Proof.bytes(32));
                    link.prefs.edit().remove("profile").apply();
                    finishStep("Perfil de voz eliminado.");
                }));
            }
            text("CONEXIÓN",12,MINT,30);
            text("Los avisos mantienen una conexión periódica con NEO. Requieren acceso a la red del servidor.",15,DIM,10);
            button(link.prefs.getBoolean("alerts",false) ? "Detener avisos" : "Activar avisos",WHITE,this::toggleAlerts);
            button("Cambiar dirección del servidor",DIM,this::changeServer);
            button("Desvincular este móvil",PINK,this::forget);
        }
        updateStatus();
        scroll.scrollTo(0,0);
    }

    private void cue(String code) {
        text("FRASE DE UNA SOLA LECTURA",12,MINT,25);
        card("C"+Proof.phrase(code).substring(1),WHITE);
        text("Pulse el botón y espere a que aparezca «Escuchando». Lea la frase completa en 4 a 10 segundos.",14,DIM,10);
    }

    private void say(String value) {
        message=value;
        info.setText(value);
        info.setVisibility(View.VISIBLE);
    }
    private void finishStep(String value) {
        busy=false;
        message=value;
        render();
    }
    private void fail(String value) {
        busy=false;
        say(value);
        scroll.smoothScrollTo(0,0);
    }

    private void updateStatus() {
        String line=!link.paired() ? "Primera conexión" : online ? "Conectado" : "Esperando al servidor";
        if (link.paired()) {
            boolean permitted=Alerts.permitted(getSystemService(NotificationManager.class));
            line+="   ·   "+(!permitted ? "Avisos bloqueados" : !Alerts.running ?
                    "Avisos apagados" : Alerts.offline ? "Avisos sin conexión" : "Avisos activos");
        }
        if (proposal!=null) line+="    ·    "+Math.max(0,(proposal.until-SystemClock.elapsedRealtime())/1000)+" s";
        status.setText(line);
    }

    private void poll() {
        if (!active || busy || polling || !link.paired() || samples!=null) return;
        polling=true;
        final long start=SystemClock.elapsedRealtime();
        final int epoch=generation;
        final String seen=proposal==null ? "" : proposal.ticket;
        work.execute(()->{
            try {
                JSONArray list=link.poll(seen);
                Link.Proposal p=list.length()==0 ? null : new Link.Proposal(list.getJSONObject(0),start);
                ui.post(()->{
                    polling=false;
                    if (!active || busy || generation!=epoch || samples!=null || !link.paired()) return;
                    online=true;
                    if ((p==null)!=(proposal==null) || (p!=null && !p.ticket.equals(proposal.ticket))) {
                        message=p==null ? "La solicitud se cerró. Consulte el resultado en NEO." : "";
                        proposal=p;
                        render();
                    }
                });
            } catch (Exception ex) {
                ui.post(()->{polling=false;online=false;});
            }
        });
    }

    private final Runnable tick=new Runnable() {
        public void run() {
            if (!active) return;
            if (proposal!=null && !busy && proposal.until<=SystemClock.elapsedRealtime()) {
                proposal=null;
                finishStep("Solicitud caducada.");
            }
            updateStatus();
            poll();
            ui.postDelayed(this,2400);
        }
    };

    @Override public void onResume() {
        super.onResume();
        active=true;
        if (link.paired() && (requestedAlerts ||
                (link.prefs.getBoolean("alerts",false) && !Alerts.running)) &&
                Alerts.permitted(getSystemService(NotificationManager.class))) startAlerts();
        ui.post(tick);
    }
    @Override public void onPause() {
        active=false;
        generation++;
        ui.removeCallbacks(tick);
        super.onPause();
    }
    @Override public void onStop() {
        if (cancel!=null) cancel.cancel();
        if (samples!=null) { samples=null; phraseCode=null; message="Registro interrumpido."; render(); }
        super.onStop();
    }
    @Override public void onDestroy() { work.shutdownNow(); super.onDestroy(); }

    private interface Signed { void use(Signature s) throws Exception; }
    private void biometric(String title,Signed action) {
        busy=true;
        try {
            Signature s=Link.signer(Link.BIO);
            cancel=new CancellationSignal();
            new BiometricPrompt.Builder(this).setTitle(title).setAllowedAuthenticators(STRONG)
                .setNegativeButton("Cancelar",getMainExecutor(),(dialog,index)->fail("Cancelado."))
                .build().authenticate(new BiometricPrompt.CryptoObject(s),cancel,getMainExecutor(),
                    new BiometricPrompt.AuthenticationCallback() {
                        @Override public void onAuthenticationSucceeded(BiometricPrompt.AuthenticationResult result) {
                            cancel=null;
                            if (isDestroyed() || isFinishing()) return;
                            try { action.use(result.getCryptoObject().getSignature()); }
                            catch (Exception e) { fail("Ha caducado la autorización. Revise la solicitud."); }
                        }
                        @Override public void onAuthenticationError(int code,CharSequence reason) {
                            cancel=null;
                            fail(reason.toString());
                        }
                    });
        } catch (Exception e) { fail("La clave biométrica no está disponible. Revise el bloqueo del teléfono."); }
    }

    private void pair() {
        try {
            String host=Link.server(address.getText().toString());
            byte[] secret=Proof.decode(invitation.getText().toString().trim());
            if (secret.length!=32) throw new IllegalArgumentException();
            if (getSystemService(BiometricManager.class).canAuthenticate(STRONG)!=BiometricManager.BIOMETRIC_SUCCESS) {
                fail("Configure primero una biometría fuerte en Android.");
                return;
            }
            busy=true;
            invitation.setText("");
            say("Preparando las claves del dispositivo…");
            work.execute(()->{
                try {
                    JSONObject req=link.prepare();
                    ui.post(()->{
                        if (!active) { fail("Vinculación interrumpida."); return; }
                        biometric("Vincular este móvil con NEO",s->{
                            req.put("proof",Link.sign(s,Link.pairProof(req)));
                            work.execute(()->{
                                try {
                                    link.pair(host,secret,req);
                                    ui.post(()->{online=true;finishStep("Móvil vinculado. Ya puede registrar su voz.");});
                                } catch (Exception e) {
                                    ui.post(()->fail("No se pudo vincular. Compruebe servidor, red y vigencia del código."));
                                }
                            });
                        });
                    });
                } catch (Exception e) { ui.post(()->fail("Android no permitió crear las claves.")); }
            });
        } catch (Exception e) { fail("Revise la dirección y el código del servidor."); }
    }

    private void enroll() {
        biometric("Registrar mi voz para autorizar",s->{
            Link.sign(s,Proof.bytes(32));
            samples=new JSONArray();
            phraseCode=Proof.challenge();
            finishStep("");
        });
    }

    private void record(Link.Proposal p) {
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO)!=PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO},1);
            return;
        }
        final int epoch=generation;
        final String code=p==null ? phraseCode : p.challenge;
        final JSONArray training=samples;
        busy=true;
        body.removeAllViews();
        status=text("VERIFICACIÓN LOCAL",12,MINT,10);
        info=text("Preparando el reconocimiento local…",18,WHITE,20);
        info.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        card("C"+Proof.phrase(code).substring(1),WHITE);
        text("La grabación termina al hacer una pausa o al salir de esta pantalla.",15,DIM,16);
        scroll.scrollTo(0,0);
        work.execute(()->{
            try {
                double[] sample=Voice.read(getApplicationContext(),code,()->active && generation==epoch,
                        ()->ui.post(()->say("Escuchando… Lea ahora la frase.")),
                        ()->ui.post(()->say("Comprobando la frase y la voz…")));
                if (p==null) {
                    if (training.length()==3 && !Voice.verify(sample,training))
                        throw new Voice.Retry("Las lecturas no coinciden. Repita la comprobación o reinicie el registro.");
                    ui.post(()->{
                        if (!active || epoch!=generation || training!=samples) { finishStep("Lectura interrumpida."); return; }
                        try {
                            if (samples.length()==3) {
                                link.save("profile",new JSONObject().put("samples",samples));
                                samples=null;
                                finishStep("Voz registrada. Las dos vías ya están activas.");
                            } else {
                                samples.put(new JSONArray(sample));
                                phraseCode=Proof.challenge();
                                finishStep("Lectura correcta.");
                            }
                        } catch (Exception e) { finishStep("No se pudo guardar el perfil."); }
                    });
                } else {
                    if (!Voice.verify(sample,link.read("profile").getJSONArray("samples")))
                        throw new Voice.Retry("La voz no coincide. La solicitud sigue pendiente.");
                    Signature signer=Link.signer(Link.VOICE);
                    ui.post(()->{
                        if (!active || epoch!=generation || p!=proposal) { finishStep("Autorización interrumpida."); return; }
                        submit(p,Link.VOICE,signer);
                    });
                }
            } catch (Voice.Retry e) {
                ui.post(()->{
                    if (p!=null) {
                        int n=p.ticket.equals(link.prefs.getString("failedTicket","")) ?
                                link.prefs.getInt("failures",0)+1 : 1;
                        link.prefs.edit().putString("failedTicket",p.ticket).putInt("failures",n).apply();
                    }
                    finishStep(e.getMessage());
                });
            } catch (Exception | LinkageError e) {
                ui.post(()->finishStep("No pude verificar la voz. Revise el micrófono y la compatibilidad del dispositivo."));
            }
        });
    }

    private void submit(Link.Proposal p,String method,Signature signature) {
        if (proposal!=p) { fail("La solicitud ya no está disponible."); return; }
        busy=true;
        say("Esperando la respuesta de NEO…");
        work.execute(()->{
            try {
                String result=link.send(p.decision(method,signature)).getString("message");
                ui.post(()->{proposal=null;finishStep(result);});
            } catch (Exception e) {
                ui.post(()->{
                    proposal=null;
                    finishStep("Sin resultado confirmado. Revise el historial antes de repetir.");
                });
            }
        });
    }

    private void toggleAlerts() {
        Intent service=new Intent(this,Alerts.class);
        if (link.prefs.getBoolean("alerts",false)) {
            link.prefs.edit().remove("alerts").apply();
            requestedAlerts=false;
            stopService(service);
            finishStep("Avisos desactivados.");
        } else if (Build.VERSION.SDK_INT>=33 &&
                checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)!=PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS},2);
        } else startAlerts();
    }

    private void startAlerts() {
        requestedAlerts=false;
        if (!Alerts.permitted(getSystemService(NotificationManager.class))) {
            fail("Permita las notificaciones y el canal Autorizaciones en los ajustes de Android.");
            return;
        }
        try {
            link.prefs.edit().putBoolean("alerts",true).apply();
            startForegroundService(new Intent(this,Alerts.class));
            finishStep("Iniciando avisos… Compruebe el estado de conexión.");
        } catch (Exception e) {
            link.prefs.edit().remove("alerts").apply();
            finishStep("Android no permitió activar los avisos.");
        }
    }

    @Override public void onRequestPermissionsResult(int code,String[] permissions,int[] grants) {
        super.onRequestPermissionsResult(code,permissions,grants);
        if (grants.length==0 || grants[0]!=PackageManager.PERMISSION_GRANTED) say("Permiso denegado.");
        else if (code==2) {
            requestedAlerts=true;
            if (active) startAlerts();
        }
        else say("Micrófono habilitado. Vuelva a pulsar para empezar.");
    }

    private void changeServer() {
        EditText field=new EditText(this);
        field.setSingleLine(true);
        field.setHint("Dirección privada con puerto");
        try { field.setText(link.read("device").getString("server")); }
        catch (Exception e) { fail("No se pudo recuperar el vínculo."); return; }
        new AlertDialog.Builder(this).setTitle("Red privada de NEO").setView(field)
            .setNegativeButton("Cancelar",null).setPositiveButton("Verificar",(dialog,which)->{
                if (busy || proposal!=null) return;
                biometric("Verificar otra dirección de NEO",s->{
                    Link.sign(s,Proof.bytes(32));
                    String server=Link.server(field.getText().toString());
                    work.execute(()->{
                        try {
                            link.changeServer(server);
                            ui.post(()->finishStep("El mismo servidor ha respondido en la nueva dirección."));
                        } catch (Exception e) { ui.post(()->fail("No pude verificar a NEO. Se conserva la dirección anterior.")); }
                    });
                });
            }).show();
    }

    private void forget() {
        new AlertDialog.Builder(this).setTitle("¿Borrar las claves de este móvil?")
            .setMessage("Revóquelo también en el servidor con el comando de desvinculación antes de volver a vincularlo.")
            .setNegativeButton("Cancelar",null).setPositiveButton("Borrar", (d,w)->{
                try {
                    generation++;
                    stopService(new Intent(this,Alerts.class));
                    link.reset();
                    proposal=null;
                    online=false;
                    finishStep("Claves locales borradas.");
                } catch (Exception e) { fail("No se completó el borrado local."); }
            }).show();
    }
}
