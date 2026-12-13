package io.neocore.owner;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.os.IBinder;

import org.json.JSONArray;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

/** Optional visible service. It never uses the microphone or executes a decision. */
public final class Alerts extends Service {
    private static final String SERVICE = "neo.connection", ALERT = "neo.requests";
    private final ScheduledExecutorService worker = Executors.newSingleThreadScheduledExecutor();
    private NotificationManager manager;
    private Link link;
    private String previous = "";
    private volatile boolean stopped;
    private boolean offline;

    public IBinder onBind(Intent intent) { return null; }

    private Notification.Builder notification(String channel, String title, String detail) {
        PendingIntent open = PendingIntent.getActivity(this,0,new Intent(this,Main.class),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        return new Notification.Builder(this,channel)
                .setSmallIcon(getApplicationInfo().icon).setContentTitle(title).setContentText(detail)
                .setVisibility(Notification.VISIBILITY_SECRET).setContentIntent(open);
    }

    private Notification connection() {
        return notification(SERVICE, "NEO  ·  Mark II", offline ? "Sin conexión. Reintentando…"
                : "Avisos activos. Pulse para gestionar.").setOnlyAlertOnce(true).setOngoing(true).build();
    }

    @Override public void onCreate() {
        super.onCreate();
        link=new Link(this);
        manager=getSystemService(NotificationManager.class);
        manager.createNotificationChannel(new NotificationChannel(SERVICE,"Conexión",NotificationManager.IMPORTANCE_LOW));
        manager.createNotificationChannel(new NotificationChannel(ALERT,"Autorizaciones",NotificationManager.IMPORTANCE_HIGH));
        startForeground(1,connection());
        worker.scheduleWithFixedDelay(this::check,0,8,TimeUnit.SECONDS);
    }

    @Override public int onStartCommand(Intent intent,int flags,int id) {
        link.prefs.edit().putBoolean("alerts",true).apply();
        return START_NOT_STICKY;
    }

    private void check() {
        try {
            JSONArray rows=link.poll();
            if (stopped) return;
            if (offline) {
                offline=false;
                manager.notify(1,connection());
            }
            String ticket=rows.length()==0 ? "" : rows.getJSONObject(0).getString("ticket");
            if (previous.equals(ticket)) return;
            if (ticket.isEmpty()) manager.cancel(2);
            else manager.notify(2,notification(ALERT,"NEO solicita su autorización",
                    "Abra NEO para revisar la operación.").setAutoCancel(true)
                    .setTimeoutAfter(Math.max(1000L,rows.getJSONObject(0).getLong("ttl")*1000L)).build());
            previous=ticket;
        } catch (Exception e) {
            if (!offline && !stopped) {
                offline=true;
                manager.notify(1,connection());
            }
        }
    }

    @Override public void onDestroy() {
        stopped=true;
        worker.shutdownNow();
        manager.cancel(2);
        link.prefs.edit().remove("alerts").apply();
        super.onDestroy();
    }
}
