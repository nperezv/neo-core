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
    static volatile boolean running;
    static volatile boolean offline;
    private volatile boolean stopped;

    static boolean permitted(NotificationManager manager) {
        NotificationChannel channel=manager.getNotificationChannel(ALERT);
        return manager.areNotificationsEnabled() && (channel==null ||
                channel.getImportance()!=NotificationManager.IMPORTANCE_NONE);
    }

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
        offline=false;
        startForeground(1,connection());
    }

    @Override public int onStartCommand(Intent intent,int flags,int id) {
        if (!link.paired() || !link.prefs.getBoolean("alerts",false)) {
            stopSelf();
            return START_NOT_STICKY;
        }
        if (!running) {
            running=true;
            worker.execute(this::check);
        }
        return START_STICKY;
    }

    private void check() {
        long start=android.os.SystemClock.elapsedRealtime();
        long delay=0;
        try {
            JSONArray rows=link.watch(previous);
            if (stopped) return;
            if (offline) {
                offline=false;
                manager.notify(1,connection());
            }
            String ticket=rows.length()==0 ? "" : rows.getJSONObject(0).getString("ticket");
            if (previous.equals(ticket)) {
                // A server without long polling returns immediately. Avoid a tight loop.
                if (android.os.SystemClock.elapsedRealtime()-start<1000) delay=2000;
                return;
            }
            if (ticket.isEmpty()) manager.cancel(2);
            else if (permitted(manager)) manager.notify(2,notification(ALERT,"NEO solicita su autorización",
                    "Abra NEO para revisar la operación.").setAutoCancel(true)
                    .setTimeoutAfter(Math.max(1000L,rows.getJSONObject(0).getLong("ttl")*1000L)).build());
            else { delay=5000; return; }
            previous=ticket;
        } catch (Exception e) {
            delay=4000;
            if (!offline && !stopped) {
                offline=true;
                manager.notify(1,connection());
            }
        } finally {
            if (!stopped) worker.schedule(this::check,delay,TimeUnit.MILLISECONDS);
        }
    }

    @Override public void onDestroy() {
        stopped=true;
        running=false;
        worker.shutdownNow();
        manager.cancel(2);
        super.onDestroy();
    }
}
