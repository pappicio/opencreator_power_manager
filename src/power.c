/*
 * OpenCreator Power Manager - native core (Creator 5).
 *
 * C port of the resident part of app/power_manager.py: web UI/API on port 8890, printer
 * monitoring through Moonraker, device automation, macro/event triggers.
 *
 * Everything that speaks a device protocol (Tasmota, Shelly, MQTT, Kasa ...) and the Klipper
 * macro-marker editing are delegated to app/pm_helper.py, a one-shot Python process that runs
 * the same functions as before and exits at once.
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

#include "happyscreen.h"
#include "json.h"
#include "util.h"
#include "oc_peer.h"

#define VERSION "1.7.0"

static char ROOT[512], DATA[600], CFG_FILE[700], STATE_FILE[700], TRIG_FILE[700], MODE_MARKER[600], API_CONFIG[600],
    PY[300], OC_DIR[400], HELPER[700], LOG_FILE[600], ENV_MR[300];
static int PORT = 8890;
static pthread_mutex_t file_mu;

static const char *envd(const char *n, const char *d)
{
    const char *v = getenv(n);
    return (v && *v) ? v : d;
}

static double wall_s(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return (double)ts.tv_sec + ts.tv_nsec / 1e9;
}

static void plog(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void plog(const char *fmt, ...)
{
    char buf[1024];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    LOGI("%s", buf);
    printf("[power-manager] %s\n", buf);
    fflush(stdout);
}

/* ------------------------------------------------------------ Python-like value helpers */

static void py_str(const Json *j, const char *def, char *out, size_t sz)
{
    if (!j) snprintf(out, sz, "%s", def);
    else if (j->t == J_STR) snprintf(out, sz, "%s", j->s);
    else if (j->t == J_NULL) snprintf(out, sz, "None");
    else if (j->t == J_BOOL) snprintf(out, sz, "%s", j->b ? "True" : "False");
    else {
        char *d = json_dump(j, -1, 0, NULL);
        snprintf(out, sz, "%s", d);
        free(d);
    }
}

static int py_float(const Json *j, double def, double *out)
{
    char buf[64], *e;
    if (!j) { *out = def; return 0; }
    switch (j->t) {
    case J_INT: *out = (double)j->i; return 0;
    case J_DBL: *out = j->d; return 0;
    case J_BOOL: *out = j->b; return 0;
    case J_STR:
        snprintf(buf, sizeof(buf), "%s", j->s);
        str_trim(buf);
        *out = strtod(buf, &e);
        return (buf[0] && !*e) ? 0 : -1;
    default: return -1;
    }
}

static long long py_int_v(const Json *j, long long def)
{
    double d;
    if (!j) return def;
    if (j->t == J_INT) return j->i;
    if (py_float(j, 0, &d) != 0) return def;
    return (long long)d;
}

static int is_str(const Json *j, const char *s) { return j && j->t == J_STR && strcmp(j->s, s) == 0; }
static const char *sval(const Json *o, const char *k, const char *def) { return jstr_or(o, k, def); }
static int jb(const Json *o, const char *k, int def)
{
    Json *j = o ? jget(o, k) : NULL;
    return j ? jtruthy(j) : def;
}

static int regex_id(const char *s, int minlen, int maxlen, int allow_dash)
{
    size_t n = strlen(s), k;
    if ((int)n < minlen || (int)n > maxlen) return 0;
    for (k = 0; k < n; k++) {
        unsigned char c = (unsigned char)s[k];
        if (!(c < 128 && (isalnum(c) || c == '_' || (allow_dash && c == '-')))) return 0;
    }
    return 1;
}

static void trunc_chars(char *s, size_t n)
{
    size_t chars = 0, i = 0;
    while (s[i]) {
        if (((unsigned char)s[i] & 0xC0) != 0x80) {
            if (chars == n) { s[i] = '\0'; break; }
            chars++;
        }
        i++;
    }
}

/* ------------------------------------------------------------ JSON files */

static Json *load_json(const char *path, const Json *def_obj)
{
    Json *j = NULL;
    char *t;
    pthread_mutex_lock(&file_mu);
    t = read_file(path, NULL, 8 << 20);
    pthread_mutex_unlock(&file_mu);
    if (t) {
        j = json_parse(t, strlen(t), NULL, 0);
        free(t);
    }
    return j ? j : json_dup(def_obj);
}

static void save_json(const char *path, const Json *j)
{
    char *d = json_dump(j, 2, 1, NULL);
    pthread_mutex_lock(&file_mu);
    if (write_file_atomic(path, d, strlen(d), 0600) != 0) LOGE("cannot save %s: %s", path, strerror(errno));
    pthread_mutex_unlock(&file_mu);
    free(d);
}

/* ------------------------------------------------------------ devices */

static Json *default_device(void)
{
    Json *d = jobj();
    jset(d, "id", jstr("printer_plug"));
    jset(d, "enabled", jbool(0));
    jset(d, "name", jstr("printer_plug"));
    jset(d, "label", jstr("Printer Power"));
    jset(d, "device_type", jstr("tasmota"));
    jset(d, "params", jobj());
    jset(d, "automation_mode", jstr("manual"));
    jset(d, "startup_action", jstr("none"));
    jset(d, "print_start_action", jstr("none"));
    jset(d, "print_finished_action", jstr("none"));
    jset(d, "print_start_hotend_threshold", jint(0));
    jset(d, "print_start_bed_threshold", jint(0));
    jset(d, "print_finished_hotend_threshold", jint(0));
    jset(d, "print_finished_bed_threshold", jint(0));
    jset(d, "print_finished_delay_seconds", jint(60));
    jset(d, "protect_off", jbool(1));
    jset(d, "hotend_threshold", jint(50));
    jset(d, "bed_threshold", jint(45));
    jset(d, "use_bed", jbool(0));
    jset(d, "delay_seconds", jint(60));
    jset(d, "energy_enabled", jbool(0));
    jset(d, "price_kwh", jdbl(0.30));
    jset(d, "currency", jstr("EUR"));
    return d;
}

static Json *default_config_raw(void)
{
    Json *c = jobj(), *a = jarr();
    jpush(a, default_device());
    jset(c, "devices", a);
    return c;
}

static const char *MODES[] = {"manual", "on_print_start", "off_after_print", "on_print_start_off_after_print", NULL};
static int in_list(const char *const *l, const char *s)
{
    for (; *l; l++) if (strcmp(*l, s) == 0) return 1;
    return 0;
}

static void set_float_field(Json *x, const char *key, double def, int nonneg)
{
    double v;
    if (py_float(jget(x, key), def, &v) != 0) v = def;
    if (nonneg && v <= 0) { jset(x, key, jint(0)); return; } /* Python max(0, x) keeps the int 0 */
    jset(x, key, jdbl(v));
}

static void set_int_field(Json *x, const char *key, long long def, int nonneg)
{
    long long v = py_int_v(jget(x, key), def);
    if (nonneg && v < 0) v = 0;
    jset(x, key, jint(v));
}

static Json *normalize_device(const Json *d, int index)
{
    Json *x = default_device();
    const Json *src = (d && d->t == J_OBJ) ? d : NULL;
    size_t k;
    char buf[400], legacy[64];
    static const char *const act_keys[] = {"startup_action", "print_start_action", "print_finished_action", NULL};
    const char *const *ak;

    for (k = 0; src && k < src->len; k++) jset(x, src->keys[k], json_dup(src->items[k]));
    jdel(x, "moonraker_url");
    jdel(x, "sbc_sync");
    jdel(x, "fan_off");
    {
        Json *p = jget(x, "params");
        jset(x, "params", (p && p->t == J_OBJ) ? json_dup(p) : jobj());
    }
    {
        Json *i = jget(x, "id"), *n = jget(x, "name");
        if (i && jtruthy(i)) py_str(i, "", buf, sizeof(buf));
        else if (n && jtruthy(n)) py_str(n, "", buf, sizeof(buf));
        else snprintf(buf, sizeof(buf), "device_%d", index + 1);
        jset(x, "id", jstr(buf));
        n = jget(x, "name");
        if (n && jtruthy(n)) py_str(n, "", buf, sizeof(buf));
        else snprintf(buf, sizeof(buf), "%s", sval(x, "id", ""));
        jset(x, "name", jstr(buf));
    }
    if (!(src && jget(src, "automation_mode")))
        jset(x, "automation_mode", jstr((src && jtruthy(jget(src, "auto_off"))) ? "off_after_print" : "manual"));
    jdel(x, "auto_off");
    {
        Json *m = jget(x, "automation_mode");
        if (!(m && m->t == J_STR && in_list(MODES, m->s))) jset(x, "automation_mode", jstr("manual"));
    }
    snprintf(legacy, sizeof(legacy), "%s", sval(x, "automation_mode", "manual"));
    if (!(src && jget(src, "startup_action"))) jset(x, "startup_action", jstr("none"));
    if (!(src && jget(src, "print_start_action")))
        jset(x, "print_start_action",
             jstr((!strcmp(legacy, "on_print_start") || !strcmp(legacy, "on_print_start_off_after_print")) ? "on" : "none"));
    if (!(src && jget(src, "print_finished_action")))
        jset(x, "print_finished_action",
             jstr((!strcmp(legacy, "off_after_print") || !strcmp(legacy, "on_print_start_off_after_print")) ? "off" : "none"));
    for (ak = act_keys; *ak; ak++) {
        Json *v = jget(x, *ak);
        if (!(v && v->t == J_STR && (!strcmp(v->s, "none") || !strcmp(v->s, "on") || !strcmp(v->s, "off"))))
            jset(x, *ak, jstr("none"));
    }
    set_float_field(x, "print_start_hotend_threshold", 0, 1);
    set_float_field(x, "print_start_bed_threshold", 0, 1);
    set_float_field(x, "print_finished_hotend_threshold", 0, 1);
    set_float_field(x, "print_finished_bed_threshold", 0, 1);
    set_int_field(x, "print_finished_delay_seconds", 60, 1);
    set_float_field(x, "hotend_threshold", 50, 0);
    set_float_field(x, "bed_threshold", 45, 0);
    set_int_field(x, "delay_seconds", 60, 1);
    set_float_field(x, "price_kwh", 0.30, 0);
    jset(x, "use_bed", jbool(jb(x, "use_bed", 0)));
    jset(x, "protect_off", jbool(jb(x, "protect_off", 1)));
    jset(x, "enabled", jbool(jb(x, "enabled", 0)));
    jset(x, "energy_enabled", jbool(jb(x, "energy_enabled", 0)));
    return x;
}

static Json *copy_str_list(const Json *a)
{
    Json *r = jarr();
    size_t k;
    for (k = 0; a && a->t == J_ARR && k < a->len; k++) jpush(r, json_dup(a->items[k]));
    return r;
}

/* cfg(): {"devices":[...normalized + hotend_objects], "hotend_objects", "hotend_discovered_at"} */
static Json *cfg(void)
{
    Json *def = default_config_raw(), *raw = load_json(CFG_FILE, def), *c = jobj(), *devs = jarr(), *src;
    size_t k;
    Json *dl = raw->t == J_OBJ ? jget(raw, "devices") : NULL;

    if (raw->t != J_OBJ) {
        json_free(raw);
        raw = json_dup(def);
        dl = jget(raw, "devices");
    }
    if (dl && dl->t == J_ARR) {
        for (k = 0; k < dl->len; k++) jpush(devs, normalize_device(dl->items[k], (int)k));
        jset(c, "devices", devs);
        jset(c, "hotend_objects", copy_str_list(jget(raw, "hotend_objects")));
        src = jget(raw, "hotend_discovered_at");
        jset(c, "hotend_discovered_at", src ? json_dup(src) : jnull());
    } else {
        jpush(devs, normalize_device(raw, 0));
        jset(c, "devices", devs);
        jset(c, "hotend_objects", copy_str_list(jget(raw, "hotend_objects")));
    }
    devs = jget(c, "devices");
    for (k = 0; k < devs->len; k++) jset(devs->items[k], "hotend_objects", copy_str_list(jget(c, "hotend_objects")));
    json_free(raw);
    json_free(def);
    return c;
}

static const char *SECRET_KEYS[] = {"token", "password", "meter_token", "api_key", NULL};
#define MASK "********"

static Json *mask_device(const Json *d)
{
    Json *x = json_dup(d), *p = jget(x, "params");
    const char *const *k;
    for (k = SECRET_KEYS; p && p->t == J_OBJ && *k; k++)
        if (jget(p, *k) && jtruthy(jget(p, *k))) jset(p, *k, jstr(MASK));
    return x;
}

static void merge_secrets(Json *d, const Json *saved)
{
    Json *p = jget(d, "params"), *old = NULL, *oldp;
    size_t k;
    const char *const *s;
    for (k = 0; saved && k < saved->len; k++)
        if (!strcmp(sval(saved->items[k], "id", ""), sval(d, "id", ""))) { old = saved->items[k]; break; }
    oldp = old ? jget(old, "params") : NULL;
    for (s = SECRET_KEYS; p && p->t == J_OBJ && *s; s++)
        if (is_str(jget(p, *s), MASK)) {
            Json *o = oldp ? jget(oldp, *s) : NULL;
            jset(p, *s, o ? json_dup(o) : jstr(""));
        }
}

static void save_devices(const Json *devices)
{
    Json *def = default_config_raw(), *old = load_json(CFG_FILE, def), *n = jobj(), *x;
    jset(n, "devices", json_dup(devices));
    x = old->t == J_OBJ ? jget(old, "hotend_objects") : NULL;
    jset(n, "hotend_objects", x ? json_dup(x) : jarr());
    x = old->t == J_OBJ ? jget(old, "hotend_discovered_at") : NULL;
    jset(n, "hotend_discovered_at", x ? json_dup(x) : jnull());
    save_json(CFG_FILE, n);
    json_free(n);
    json_free(old);
    json_free(def);
    hs_edited();                /* another name, one less */
}

/* ------------------------------------------------------------ name resolution / mode / Moonraker */

typedef struct { char host[200]; char ip[64]; int v6, ok; double until; } ResEnt;
static ResEnt rescache[16];
static pthread_mutex_t res_mu = PTHREAD_MUTEX_INITIALIZER;

static int resolve_cached(const char *host, char *ip, size_t sz, int *v6)
{
    int k, slot = 0, rc;
    double now = wall_s();
    pthread_mutex_lock(&res_mu);
    for (k = 0; k < 16; k++)
        if (rescache[k].host[0] && !strcmp(rescache[k].host, host) && now < rescache[k].until) {
            int ok = rescache[k].ok;
            if (ok) { snprintf(ip, sz, "%s", rescache[k].ip); if (v6) *v6 = rescache[k].v6; }
            pthread_mutex_unlock(&res_mu);
            return ok ? 0 : -1;
        }
    pthread_mutex_unlock(&res_mu);
    rc = resolve_host_ip(host, ip, sz, v6);
    pthread_mutex_lock(&res_mu);
    for (k = 0; k < 16; k++) if (!rescache[k].host[0] || now >= rescache[k].until) { slot = k; break; }
    snprintf(rescache[slot].host, sizeof(rescache[slot].host), "%s", host);
    rescache[slot].ok = rc == 0;
    if (rc == 0) { snprintf(rescache[slot].ip, sizeof(rescache[slot].ip), "%s", ip); rescache[slot].v6 = v6 ? *v6 : 0; }
    rescache[slot].until = now + (rc == 0 ? 60 : 5);
    pthread_mutex_unlock(&res_mu);
    return rc;
}

static void remote_host(char *out, size_t sz)
{
    if (oc_peer_linked(out, sz) == 0) return;
    char *t = read_file(API_CONFIG, NULL, 1 << 20);
    Json *j = t ? json_parse(t, strlen(t), NULL, 0) : NULL;
    out[0] = '\0';
    if (j && j->t == J_OBJ) {
        Json *h = jget(j, "remote_host");
        if (h && jtruthy(h)) py_str(h, "", out, sz);
        str_trim(out);
    }
    json_free(j);
    free(t);
    if (!out[0]) snprintf(out, sz, "opencreatorsbc.local");
}

static int tunneled(void)
{
    struct stat st;
    return stat(MODE_MARKER, &st) == 0 && (st.st_mode & 0111);
}

static const char *current_mode(void) { return tunneled() ? "tunneled" : "soc"; }

static int resolve_sbc_ip(char *ip, size_t sz)
{
    char host[256];
    int v6 = 0;
    remote_host(host, sizeof(host));
    if (resolve_cached(host, ip, sz, &v6) != 0 || v6 || starts_with(ip, "127.")) return -1;
    return 0;
}

static int moonraker_base(char *out, size_t sz, char *err, size_t esz)
{
    char ip[64], host[256];
    if (ENV_MR[0]) { snprintf(out, sz, "%s", ENV_MR); return 0; }
    if (!tunneled()) { snprintf(out, sz, "http://127.0.0.1:7125"); return 0; }
    if (resolve_sbc_ip(ip, sizeof(ip)) != 0) {
        remote_host(host, sizeof(host));
        snprintf(err, esz, "Tunneled mode: cannot resolve %s", host);
        return -1;
    }
    snprintf(out, sz, "http://%s:7125", ip);
    return 0;
}

static const char *http_reason(int c)
{
    switch (c) {
    case 400: return "Bad Request";
    case 401: return "Unauthorized";
    case 403: return "Forbidden";
    case 404: return "Not Found";
    case 405: return "Method Not Allowed";
    case 500: return "Internal Server Error";
    case 502: return "Bad Gateway";
    case 503: return "Service Unavailable";
    }
    return "Error";
}

/* GET/POST on an explicit base. payload != NULL -> POST json. On success *out = parsed json ({} if empty). */
static int http_json(const char *base, const char *endpoint, const Json *payload, int timeout, Json **out, char *err,
                     size_t esz)
{
    char url[1200];
    char *body = payload ? json_dump(payload, -1, 1, NULL) : NULL;
    HttpResp r;
    int rc;

    snprintf(url, sizeof(url), "%s%s", base, endpoint);
    rc = http_request(payload ? "POST" : "GET", url, payload ? "Content-Type: application/json\r\n" : NULL, body,
                      body ? strlen(body) : 0, timeout, 4 << 20, &r);
    free(body);
    if (rc != 0) { snprintf(err, esz, "%s", r.err); return -1; }
    if (r.status >= 400) {
        snprintf(err, esz, "HTTP Error %d: %s", r.status, http_reason(r.status));
        http_resp_free(&r);
        return -1;
    }
    if (out) {
        char e2[160] = "";
        size_t n = r.len;
        const char *p = r.body ? r.body : "";
        while (n && isspace((unsigned char)*p)) { p++; n--; }
        if (n == 0) *out = jobj();
        else {
            *out = json_parse(r.body, r.len, e2, sizeof(e2));
            if (!*out) { snprintf(err, esz, "%s", e2); http_resp_free(&r); return -1; }
        }
    }
    http_resp_free(&r);
    return 0;
}

static int mr_call(const char *endpoint, const Json *payload, Json **out, char *err, size_t esz)
{
    char base[300];
    if (moonraker_base(base, sizeof(base), err, esz) != 0) return -1;
    return http_json(base, endpoint, payload, 5, out, err, esz);
}

static void urlquote(const char *s, char *out, size_t sz)
{
    size_t o = 0;
    for (; *s && o + 4 < sz; s++) {
        unsigned char c = (unsigned char)*s;
        if (isalnum(c) || c == '_' || c == '.' || c == '-' || c == '~') out[o++] = (char)c;
        else o += (size_t)snprintf(out + o, sz - o, "%%%02X", c);
    }
    out[o] = '\0';
}

static int hotend_name_ok(const char *n)
{
    size_t k;
    if (strncmp(n, "extruder", 8) != 0) return 0;
    for (k = 8; n[k]; k++) if (!isdigit((unsigned char)n[k])) return 0;
    return 1;
}

static int hotend_cmp(const void *a, const void *b)
{
    const char *x = *(char *const *)a, *y = *(char *const *)b;
    long kx = strcmp(x, "extruder") == 0 ? 0 : (strlen(x) > 8 ? atol(x + 8) : 0);
    long ky = strcmp(y, "extruder") == 0 ? 0 : (strlen(y) > 8 ? atol(y + 8) : 0);
    int fx = strcmp(x, "extruder") == 0, fy = strcmp(y, "extruder") == 0;
    if (fx != fy) return fx ? -1 : 1;
    if (kx != ky) return kx < ky ? -1 : 1;
    return strcmp(x, y);
}

/* sorted hotend names from an objects list result array; returns Json array of strings */
static Json *hotends_from_objects(const Json *objs)
{
    const char **names = calloc(objs && objs->t == J_ARR ? objs->len + 1 : 1, sizeof(char *));
    size_t n = 0, k;
    Json *res = jarr();
    for (k = 0; objs && objs->t == J_ARR && k < objs->len; k++)
        if (objs->items[k]->t == J_STR && hotend_name_ok(objs->items[k]->s)) names[n++] = objs->items[k]->s;
    qsort(names, n, sizeof(char *), hotend_cmp);
    for (k = 0; k < n; k++) jpush(res, jstr(names[k]));
    free(names);
    return res;
}

/* Ask Moonraker which extruders exist; persists them. Returns array or NULL (err). */
static Json *discover_hotends(int persist, char *err, size_t esz)
{
    Json *d = NULL, *objs, *names;
    if (mr_call("/printer/objects/list", NULL, &d, err, esz) != 0) return NULL;
    objs = jget(jget(d, "result"), "objects");
    names = hotends_from_objects(objs);
    json_free(d);
    if (names->len == 0) {
        json_free(names);
        snprintf(err, esz, "Moonraker reports no extruder heater objects");
        return NULL;
    }
    if (persist) {
        Json *def = default_config_raw(), *raw = load_json(CFG_FILE, def);
        if (raw->t != J_OBJ) { json_free(raw); raw = jobj(); }
        jset(raw, "hotend_objects", json_dup(names));
        jset(raw, "hotend_discovered_at", jint((long long)time(NULL)));
        save_json(CFG_FILE, raw);
        json_free(raw);
        json_free(def);
    }
    return names;
}

static Json *ps_error(const char *msg)
{
    Json *r = jobj();
    jset(r, "ok", jbool(0));
    jset(r, "error", jstr(msg));
    jset(r, "print", jstr("unknown"));
    jset(r, "hotends", jarr());
    jset(r, "hotend_count", jint(0));
    return r;
}

static Json *printer_status(const Json *dev)
{
    Json *names = copy_str_list(dev ? jget(dev, "hotend_objects") : NULL), *d = NULL, *st, *hs = jarr(), *res, *first;
    char err[300] = "", path[1500], q[200];
    size_t k;

    if (names->len == 0) {
        json_free(names);
        names = discover_hotends(1, err, sizeof(err));
        if (!names) return ps_error(err);
    }
    snprintf(path, sizeof(path), "/printer/objects/query?print_stats&heater_bed");
    for (k = 0; k < names->len; k++) {
        urlquote(names->items[k]->s, q, sizeof(q));
        strncat(path, "&", sizeof(path) - strlen(path) - 1);
        strncat(path, q, sizeof(path) - strlen(path) - 1);
    }
    if (mr_call(path, NULL, &d, err, sizeof(err)) != 0) { json_free(names); return ps_error(err); }
    st = jget(jget(d, "result"), "status");
    for (k = 0; k < names->len; k++) {
        Json *obj = st ? jget(st, names->items[k]->s) : NULL, *h = jobj(), *t, *tg;
        int has = obj && ((obj->t == J_OBJ && obj->len) || (obj->t != J_OBJ && jtruthy(obj)));
        t = has && obj->t == J_OBJ ? jget(obj, "temperature") : NULL;
        tg = has && obj->t == J_OBJ ? jget(obj, "target") : NULL;
        jset(h, "name", json_dup(names->items[k]));
        jset(h, "temperature", t ? json_dup(t) : jnull());
        jset(h, "target", tg ? json_dup(tg) : jnull());
        jset(h, "available", jbool(has));
        jpush(hs, h);
    }
    res = jobj();
    jset(res, "ok", jbool(1));
    {
        Json *ps = st ? jget(jget(st, "print_stats"), "state") : NULL, *bed = st ? jget(st, "heater_bed") : NULL, *x;
        jset(res, "print", ps ? json_dup(ps) : jstr("unknown"));
        jset(res, "hotends", hs);
        jset(res, "hotend_count", jint((long long)names->len));
        jset(res, "hotend_objects", json_dup(names));
        first = hs->len ? hs->items[0] : NULL;
        x = first ? jget(first, "temperature") : NULL;
        jset(res, "hotend", x ? json_dup(x) : jnull());
        x = first ? jget(first, "target") : NULL;
        jset(res, "hotend_target", x ? json_dup(x) : jnull());
        x = bed ? jget(bed, "temperature") : NULL;
        jset(res, "bed", x ? json_dup(x) : jnull());
        x = bed ? jget(bed, "target") : NULL;
        jset(res, "bed_target", x ? json_dup(x) : jnull());
    }
    json_free(names);
    json_free(d);
    return res;
}

/* --- temperature predicates (Python event_temperature_met / all_hotends_cool) */

static int num_of(const Json *j, double *v) { return j && j->t != J_NULL && py_float(j, 0, v) == 0; }

static int event_temperature_met(const Json *s, double hot, double bed, int use_bed, int heating)
{
    size_t k;
    double v;
    if (hot > 0) {
        Json *hs = jget(s, "hotends");
        if (!hs || hs->t != J_ARR || hs->len == 0) return 0;
        for (k = 0; k < hs->len; k++) {
            Json *h = hs->items[k];
            if (!jb(h, "available", 0) || !num_of(jget(h, "temperature"), &v)) return 0;
            if (heating ? !(v >= hot) : !(v <= hot)) return 0;
        }
    }
    if (use_bed && bed > 0) {
        if (!num_of(jget(s, "bed"), &v)) return 0;
        if (heating ? !(v >= bed) : !(v <= bed)) return 0;
    }
    return 1;
}

static int all_hotends_cool(const Json *s, double thr)
{
    Json *hs = jget(s, "hotends");
    size_t k;
    double v, t;
    if (!hs || hs->t != J_ARR || hs->len == 0) return 0;
    for (k = 0; k < hs->len; k++) {
        Json *h = hs->items[k], *tg = jget(h, "target");
        if (!jb(h, "available", 0) || !num_of(jget(h, "temperature"), &v) || v > thr) return 0;
        t = 0;
        if (tg && jtruthy(tg)) py_float(tg, 0, &t);
        if (t != 0) return 0;
    }
    return 1;
}

static int bed_not_cool(const Json *s, const Json *d)
{
    double v, t = 0, lim;
    Json *tg = jget(s, "bed_target");
    py_float(jget(d, "bed_threshold"), 45, &lim);
    if (!num_of(jget(s, "bed"), &v)) return 1;
    if (v > lim) return 1;
    if (tg && jtruthy(tg)) py_float(tg, 0, &t);
    return t > 0;
}

/* ------------------------------------------------------------ Python helper */

/* job: {"cmd":...}. On success *result = helper "result" (owned). */
static int helper_call(const Json *job, Json **result, char *err, size_t esz, int timeout)
{
    char *argv[] = {PY, HELPER, NULL};
    char *in = json_dump(job, -1, 1, NULL), *out = NULL, e2[1024] = "";
    size_t outlen = 0;
    int rc;
    Json *ans;

    rc = run_child(argv, in, strlen(in), &out, &outlen, e2, sizeof(e2), timeout);
    free(in);
    if (e2[0]) {
        char *l, *save = NULL;
        for (l = strtok_r(e2, "\n", &save); l; l = strtok_r(NULL, "\n", &save)) {
            if (strstr(l, "Traceback") || starts_with(l, "[power-manager]") || starts_with(l, " ")) {
                if (starts_with(l, "[power-manager]")) l += 16;
                LOGI("helper: %s", l);
            }
        }
    }
    if (rc != 0 || !out) {
        snprintf(err, esz, "Helper failed (exit %d)", rc);
        free(out);
        return -1;
    }
    ans = json_parse(out, outlen, NULL, 0);
    free(out);
    if (!ans || ans->t != J_OBJ) {
        json_free(ans);
        snprintf(err, esz, "Helper returned invalid data");
        return -1;
    }
    if (!jb(ans, "ok", 0)) {
        snprintf(err, esz, "%s", sval(ans, "error", "Helper error"));
        json_free(ans);
        return -1;
    }
    if (result) {
        Json *r = jget(ans, "result");
        *result = r ? json_dup(r) : jobj();
    }
    json_free(ans);
    return 0;
}

static int helper_device(const char *cmd, const Json *dev, const char *action, Json **result, char *err, size_t esz,
                         int timeout)
{
    Json *job = jobj();
    int rc;
    jset(job, "cmd", jstr(cmd));
    jset(job, "device", json_dup(dev));
    if (action) jset(job, "action", jstr(action));
    rc = helper_call(job, result, err, esz, timeout);
    json_free(job);
    return rc;
}

static const char *ALLOWED_OFF[] = {"idle", "complete", "cancelled", "standby", "error", NULL};

/* manual / automatic device action with the "protect off" checks. */
static int direct_power(const Json *d, const char *action, Json **result, char *err, size_t esz)
{
    if (strcmp(action, "on") && strcmp(action, "off")) {
        snprintf(err, esz, "Invalid action");
        return -1;
    }
    if (!is_str(jget(d, "device_type"), "wled") && !strcmp(action, "off") && jb(d, "protect_off", 1)) {
        Json *st = printer_status(d);
        double thr = 50;
        const char *ps;
        if (!jb(st, "ok", 0)) { snprintf(err, esz, "Moonraker unavailable: refusing power off"); json_free(st); return -1; }
        ps = sval(st, "print", "unknown");
        if (!in_list(ALLOWED_OFF, ps)) {
            snprintf(err, esz, "Power off blocked: printer state is %s", ps);
            json_free(st);
            return -1;
        }
        py_float(jget(d, "hotend_threshold"), 50, &thr);
        if (!all_hotends_cool(st, thr)) {
            snprintf(err, esz, "Power off blocked: every detected hotend must be available, target off and below threshold");
            json_free(st);
            return -1;
        }
        if (jb(d, "use_bed", 0) && bed_not_cool(st, d)) {
            snprintf(err, esz, "Power off blocked: heated bed is not cool");
            json_free(st);
            return -1;
        }
        json_free(st);
    }
    return helper_device("action", d, action, result, err, esz, 60);
}

static void automation_action(const Json *d, const char *action, const char *what)
{
    char err[512];
    Json *r = NULL;
    if (direct_power(d, action, &r, err, sizeof(err)) != 0)
        printf("%s failed for %s: %s\n", what, sval(d, "id", ""), err), fflush(stdout), LOGW("%s failed for %s: %s", what, sval(d, "id", ""), err);
    json_free(r);
}

/* ------------------------------------------------------------ energy */

static int meter_kwh(const Json *d, double *kwh)
{
    Json *r = NULL, *v;
    char err[300];
    if (helper_device("meter", d, NULL, &r, err, sizeof(err), 30) != 0) { plog("energy meter failed for %s: %s", sval(d, "id", ""), err); return -1; }
    v = jget(r, "kwh");
    if (!v || v->t == J_NULL || py_float(v, 0, kwh) != 0) { json_free(r); return 1; }
    json_free(r);
    return 0;
}

static double round_to(double v, int places)
{
    double m = 1;
    int k;
    for (k = 0; k < places; k++) m *= 10;
    return (double)(long long)(v * m + (v >= 0 ? 0.5 : -0.5)) / m;
}

static void record_print_energy(double start, double end, const Json *c)
{
    double delta = end - start > 0 ? end - start : 0, price = 0;
    Json *empty = jobj(), *data = load_json(STATE_FILE, empty), *devs, *recs, *item, *lp, *nrecs;
    const char *id = sval(c, "id", "");
    size_t k;

    py_float(jget(c, "price_kwh"), 0, &price);
    if (data->t != J_OBJ) { json_free(data); data = jobj(); }
    devs = jget(data, "devices");
    if (!devs || devs->t != J_OBJ) { devs = jobj(); jset(data, "devices", devs); devs = jget(data, "devices"); }
    recs = jget(devs, id);
    if (!recs || recs->t != J_ARR) { jset(devs, id, jarr()); recs = jget(devs, id); }
    item = jobj();
    jset(item, "timestamp", jint((long long)time(NULL)));
    jset(item, "energy_kwh", jdbl(round_to(delta, 6)));
    jset(item, "cost", jdbl(round_to(delta * price, 4)));
    jset(item, "currency", json_dup(jget(c, "currency") ? jget(c, "currency") : jstr("EUR")));
    jpush(recs, json_dup(item));
    nrecs = jarr();
    for (k = recs->len > 200 ? recs->len - 200 : 0; k < recs->len; k++) jpush(nrecs, json_dup(recs->items[k]));
    jset(devs, id, nrecs);
    lp = jget(data, "last_print_by_device");
    if (!lp || lp->t != J_OBJ) { jset(data, "last_print_by_device", jobj()); lp = jget(data, "last_print_by_device"); }
    jset(lp, id, item);
    save_json(STATE_FILE, data);
    json_free(data);
    json_free(empty);
}

/* ------------------------------------------------------------ worker (automation) */

typedef struct {
    char id[80];
    char last_state[32];
    int has_last, was_printing, has_start_kwh;
    double cooling_since, print_start_kwh, fail_until;
    char start_pending[8], finish_pending[8];
    int fails;
} RT;
static RT *rts;
static size_t nrts;

static RT *rt_for(const char *id)
{
    size_t k;
    for (k = 0; k < nrts; k++) if (!strcmp(rts[k].id, id)) return &rts[k];
    rts = realloc(rts, (nrts + 1) * sizeof(RT));
    memset(&rts[nrts], 0, sizeof(RT));
    snprintf(rts[nrts].id, sizeof(rts[nrts].id), "%s", id);
    return &rts[nrts++];
}

static int terminal_state(const char *s)
{
    return !strcmp(s, "complete") || !strcmp(s, "cancelled") || !strcmp(s, "idle") || !strcmp(s, "standby") ||
           !strcmp(s, "error");
}

static double dget(const Json *d, const char *k, double def)
{
    double v = def;
    py_float(jget(d, k), def, &v);
    return v;
}

static void *worker_thread(void *arg)
{
    (void)arg;
    {
        Json *c = cfg();
        Json *devs = jget(c, "devices");
        size_t k;
        int pass;
        for (pass = 0; pass < 2; pass++)
            for (k = 0; k < devs->len; k++) {
                Json *d = devs->items[k];
                if (jb(d, "enabled", 0) && is_str(jget(d, "startup_action"), pass == 0 ? "on" : "off"))
                    automation_action(d, pass == 0 ? "on" : "off", pass == 0 ? "Startup ON" : "Startup OFF");
            }
        json_free(c);
    }
    for (;;) {
        Json *c, *devs, *shared;
        Json **on_a = NULL, **off_a = NULL, **del_a = NULL;
        size_t k, non = 0, noff = 0, ndel = 0, nd = 0;
        Json **list = NULL;

        sleep(5);
        c = cfg();
        devs = jget(c, "devices");
        list = calloc(devs->len + 1, sizeof(Json *));
        for (k = 0; k < devs->len; k++) if (jb(devs->items[k], "enabled", 0)) list[nd++] = devs->items[k];
        if (!nd) { free(list); json_free(c); continue; }
        on_a = calloc(nd, sizeof(Json *));
        off_a = calloc(nd, sizeof(Json *));
        del_a = calloc(nd, sizeof(Json *));
        shared = printer_status(list[0]);

        for (k = 0; k < nd; k++) {
            Json *d = list[k];
            RT *r = rt_for(sval(d, "id", ""));
            char state[32], action[8];
            int started, finished, terminal;

            snprintf(state, sizeof(state), "%s", sval(shared, "print", "unknown"));
            if (!jb(shared, "ok", 0)) {
                r->cooling_since = 0;
                snprintf(r->last_state, sizeof(r->last_state), "%s", state);
                r->has_last = 1;
                continue;
            }
            {
                int prev_active = r->has_last && (!strcmp(r->last_state, "printing") || !strcmp(r->last_state, "paused"));
                started = !strcmp(state, "printing") && !prev_active;
                finished = prev_active && terminal_state(state);
            }
            if (!strcmp(state, "printing")) r->was_printing = 1;
            if (started) {
                snprintf(r->start_pending, sizeof(r->start_pending), "%s", sval(d, "print_start_action", "none"));
                r->cooling_since = 0;
            }
            if (!strcmp(r->start_pending, "on") || !strcmp(r->start_pending, "off")) {
                if ((!strcmp(state, "printing") || !strcmp(state, "paused")) &&
                    event_temperature_met(shared, dget(d, "print_start_hotend_threshold", 0),
                                          dget(d, "print_start_bed_threshold", 0), jb(d, "use_bed", 0), 1)) {
                    if (!strcmp(r->start_pending, "on")) on_a[non++] = d; else off_a[noff++] = d;
                    r->start_pending[0] = '\0';
                } else if (strcmp(state, "printing") && strcmp(state, "paused")) {
                    r->start_pending[0] = '\0';
                }
            }
            if (jb(d, "energy_enabled", 0) && (started || finished)) {
                double cur = 0;
                int mrc = meter_kwh(d, &cur);
                if (mrc == 0 || mrc == 1) {
                    if (started) { r->has_start_kwh = mrc == 0; r->print_start_kwh = cur; }
                    if (finished && r->has_start_kwh && mrc == 0) record_print_energy(r->print_start_kwh, cur, d);
                }
                if (finished) r->has_start_kwh = 0;
            }
            if (finished) {
                snprintf(r->finish_pending, sizeof(r->finish_pending), "%s", sval(d, "print_finished_action", "none"));
                r->cooling_since = 0;
                r->was_printing = 1;
            }
            snprintf(action, sizeof(action), "%s", r->finish_pending);
            terminal = terminal_state(state);
            if (terminal && (!strcmp(action, "on") || !strcmp(action, "off"))) {
                int temp_ok = event_temperature_met(shared, dget(d, "print_finished_hotend_threshold", 0),
                                                    dget(d, "print_finished_bed_threshold", 0), jb(d, "use_bed", 0), 0);
                if (temp_ok) {
                    if (r->cooling_since == 0) r->cooling_since = wall_s();
                    if (wall_s() - r->cooling_since >= dget(d, "print_finished_delay_seconds", 60)) {
                        if (!strcmp(action, "on")) {
                            on_a[non++] = d;
                            r->finish_pending[0] = '\0'; r->was_printing = 0; r->cooling_since = 0;
                        } else if (is_str(jget(d, "device_type"), "wled")) {
                            off_a[noff++] = d;
                            r->finish_pending[0] = '\0'; r->was_printing = 0; r->cooling_since = 0;
                        } else {
                            del_a[ndel++] = d;
                        }
                    }
                } else {
                    r->cooling_since = 0;
                }
            } else if (!strcmp(state, "printing") || !strcmp(state, "paused")) {
                r->cooling_since = 0;
            }
            snprintf(r->last_state, sizeof(r->last_state), "%s", state);
            r->has_last = 1;
        }

        for (k = 0; k < non; k++) automation_action(on_a[k], "on", "Automatic ON");
        for (k = 0; k < noff; k++) automation_action(off_a[k], "off", "Automatic OFF");
        for (k = 0; k < ndel; k++) {
            Json *d = del_a[k], *latest;
            RT *rt = rt_for(sval(d, "id", ""));
            char err[512];
            Json *res = NULL;
            if (wall_s() < rt->fail_until) continue;
            latest = printer_status(d);
            if (!jb(latest, "ok", 0) || !in_list(ALLOWED_OFF, sval(latest, "print", ""))) { json_free(latest); continue; }
            if (!is_str(jget(d, "device_type"), "wled") && jb(d, "protect_off", 1)) {
                if (!all_hotends_cool(latest, dget(d, "hotend_threshold", 50)) ||
                    (jb(d, "use_bed", 0) && bed_not_cool(latest, d))) {
                    json_free(latest);
                    continue;
                }
            }
            json_free(latest);
            if (direct_power(d, "off", &res, err, sizeof(err)) == 0) {
                rt->was_printing = 0; rt->cooling_since = 0; rt->finish_pending[0] = '\0'; rt->fails = 0;
            } else {
                rt->fails++;
                rt->fail_until = wall_s() + (rt->fails > 5 ? 300 : (10.0 * (1 << rt->fails) > 300 ? 300 : 10.0 * (1 << rt->fails)));
                plog("Automatic cooldown OFF failed for %s (attempt %d, retry in %d s): %s", sval(d, "id", ""), rt->fails,
                     (int)(rt->fail_until - wall_s()), err);
            }
            json_free(res);
        }
        free(on_a); free(off_a); free(del_a); free(list);
        json_free(shared);
        json_free(c);
    }
    return NULL;
}

/* ------------------------------------------------------------ triggers */

static const char *EVENT_IDS[] = {"print_started", "print_paused", "print_resumed", "print_cancelled", "print_complete",
                                  "print_error", "homed", "klipper_error", "idle", NULL};
static const char *EVENT_LABELS[] = {"Print started", "Print paused", "Print resumed", "Print cancelled",
                                     "Print complete", "Print error", "Homing complete (X, Y and Z)",
                                     "Klipper error / shutdown", "Printer idle (idle timeout)"};

static pthread_mutex_t tmu = PTHREAD_MUTEX_INITIALIZER;
static char ts_state[16] = "idle", ts_message[1024];
static long long ts_time;
static Json *last_map;

static void set_tstate(const char *state, const char *msg)
{
    pthread_mutex_lock(&tmu);
    snprintf(ts_state, sizeof(ts_state), "%s", state);
    snprintf(ts_message, sizeof(ts_message), "%s", msg);
    ts_time = (long long)time(NULL);
    pthread_mutex_unlock(&tmu);
}

/* strict: fill err and return NULL on the first invalid trigger */
static Json *sanitize_triggers(const Json *raw, const Json *devices, int strict, char *err, size_t esz)
{
    Json *out = jarr(), *ids = jobj();
    size_t k, q;

    for (k = 0; raw && raw->t == J_ARR && k < raw->len; k++) {
        const Json *t = raw->items[k];
        char tid[80], label[400], macro[400], ev[200], devid[400], msg[600];
        const char *kind, *position, *action;
        long long delay;
        int known = 0;
        Json *x;

        msg[0] = '\0';
        if (t->t != J_OBJ) { snprintf(msg, sizeof(msg), "Invalid trigger"); goto invalid; }
        py_str(jget(t, "id") && jtruthy(jget(t, "id")) ? jget(t, "id") : NULL, "", tid, sizeof(tid));
        if (!regex_id(tid, 1, 40, 0) || jget(ids, tid)) {
            char hx[16];
            rand_hex(hx, 3);
            snprintf(tid, sizeof(tid), "t%s", hx);
        }
        kind = is_str(jget(t, "kind"), "event") ? "event" : "macro";
        {
            double dv = 0;
            Json *dj = jget(t, "delay_s");
            if (dj && jtruthy(dj) && py_float(dj, 0, &dv) == 0) delay = (long long)dv; else delay = 0;
            if (delay < 0) delay = 0;
            if (delay > 3600) delay = 3600;
        }
        py_str(jget(t, "label") && jtruthy(jget(t, "label")) ? jget(t, "label") : NULL, "", label, sizeof(label));
        trunc_chars(label, 60);
        position = is_str(jget(t, "position"), "end") ? "end" : "start";
        py_str(jget(t, "device_id") && jtruthy(jget(t, "device_id")) ? jget(t, "device_id") : NULL, "", devid, sizeof(devid));
        action = is_str(jget(t, "action"), "off") ? "off" : "on";
        macro[0] = ev[0] = '\0';
        if (!strcmp(kind, "macro")) {
            py_str(jget(t, "macro") && jtruthy(jget(t, "macro")) ? jget(t, "macro") : NULL, "", macro, sizeof(macro));
            str_trim(macro);
            if (!regex_id(macro, 1, 64, 0)) {
                char m40[400];
                snprintf(m40, sizeof(m40), "%s", macro);
                trunc_chars(m40, 40);
                snprintf(msg, sizeof(msg), "Invalid macro name: %s", m40);
                goto invalid;
            }
        } else {
            Json *e = jget(t, "event");
            if (!(e && e->t == J_STR && in_list(EVENT_IDS, e->s))) {
                char e40[400];
                py_str(e, "None", e40, sizeof(e40));
                trunc_chars(e40, 40);
                snprintf(msg, sizeof(msg), "Invalid event: %s", e40);
                goto invalid;
            }
            snprintf(ev, sizeof(ev), "%s", e->s);
        }
        {
            char d40[400];
            snprintf(d40, sizeof(d40), "%s", devid);
            trunc_chars(d40, 40);
            if (!strcmp(kind, "macro") && !regex_id(devid, 1, 64, 1)) {
                snprintf(msg, sizeof(msg), "Device id not usable in a macro (letters, digits, _ and - only): %s", d40);
                goto invalid;
            }
            for (q = 0; devices && q < devices->len; q++) if (!strcmp(sval(devices->items[q], "id", ""), devid)) known = 1;
            if (!known) { snprintf(msg, sizeof(msg), "Trigger device not found: %s", d40); goto invalid; }
        }
        x = jobj();
        jset(x, "id", jstr(tid));
        jset(x, "label", jstr(label));
        jset(x, "kind", jstr(kind));
        jset(x, "macro", jstr(macro));
        jset(x, "event", jstr(ev));
        jset(x, "position", jstr(position));
        jset(x, "device_id", jstr(devid));
        jset(x, "action", jstr(action));
        jset(x, "delay_s", jint(delay));
        jset(x, "enabled", jbool(jget(t, "enabled") ? jtruthy(jget(t, "enabled")) : 1));
        jset(ids, tid, jbool(1));
        jpush(out, x);
        continue;
    invalid:
        if (strict) {
            snprintf(err, esz, "%s", msg);
            json_free(out);
            json_free(ids);
            return NULL;
        }
    }
    json_free(ids);
    return out;
}

static Json *load_triggers(int strict, char *err, size_t esz)
{
    Json *empty = jobj(), *raw = load_json(TRIG_FILE, empty), *c = cfg(), *res;
    res = sanitize_triggers(raw->t == J_OBJ ? jget(raw, "triggers") : NULL, jget(c, "devices"), strict, err, esz);
    json_free(raw);
    json_free(empty);
    json_free(c);
    return res;
}

static void save_triggers(const Json *triggers, const Json *pending /* NULL = keep */)
{
    Json *empty = jobj(), *old = load_json(TRIG_FILE, empty), *n = jobj(), *p;
    jset(n, "triggers", json_dup(triggers));
    if (pending) jset(n, "pending_restart", json_dup(pending));
    else {
        p = old->t == J_OBJ ? jget(old, "pending_restart") : NULL;
        jset(n, "pending_restart", p ? json_dup(p) : jarr());
    }
    save_json(TRIG_FILE, n);
    json_free(n);
    json_free(old);
    json_free(empty);
}

typedef struct { Json *triggers; } ApplyJob;

static void *apply_thread(void *arg)
{
    ApplyJob *a = arg;
    Json *job = jobj(), *res = NULL;
    char err[600];
    jset(job, "cmd", jstr("apply-triggers"));
    jset(job, "triggers", a->triggers);
    set_tstate("running", "Updating the macros\xe2\x80\xa6");
    if (helper_call(job, &res, err, sizeof(err), 400) == 0) set_tstate("done", sval(res, "message", ""));
    else set_tstate("error", err);
    json_free(res);
    json_free(job);
    free(a);
    return NULL;
}

static void apply_triggers_async(const Json *triggers)
{
    pthread_t t;
    pthread_attr_t at;
    ApplyJob *a = calloc(1, sizeof(*a));
    a->triggers = json_dup(triggers);
    set_tstate("running", "Updating the macros\xe2\x80\xa6");
    pthread_attr_init(&at);
    pthread_attr_setdetachstate(&at, PTHREAD_CREATE_DETACHED);
    pthread_attr_setstacksize(&at, 192 * 1024);
    if (pthread_create(&t, &at, apply_thread, a) != 0) { json_free(a->triggers); free(a); }
    pthread_attr_destroy(&at);
}

static int remove_triggers_for_device(const char *id)
{
    Json *empty = jobj(), *raw = load_json(TRIG_FILE, empty), *all, *kept = jarr();
    size_t k;
    int removed;
    all = raw->t == J_OBJ ? jget(raw, "triggers") : NULL;
    for (k = 0; all && all->t == J_ARR && k < all->len; k++) {
        Json *t = all->items[k];
        if (t->t == J_OBJ && !strcmp(sval(t, "device_id", ""), id)) continue;
        jpush(kept, json_dup(t));
    }
    removed = !(all && all->t == J_ARR && kept->len == all->len);
    if (removed) { save_triggers(kept, NULL); apply_triggers_async(kept); }
    json_free(kept);
    json_free(raw);
    json_free(empty);
    return removed;
}

static void *retry_thread(void *arg)
{
    (void)arg;
    for (;;) {
        Json *empty = jobj(), *raw;
        Json *pend;
        sleep(30);
        raw = load_json(TRIG_FILE, empty);
        pend = raw->t == J_OBJ ? jget(raw, "pending_restart") : NULL;
        if (pend && pend->t == J_ARR && pend->len) {
            Json *job = jobj();
            char err[300];
            jset(job, "cmd", jstr("retry-pending"));
            if (helper_call(job, NULL, err, sizeof(err), 400) != 0) plog("pending restart retry: %s", err);
            json_free(job);
        }
        json_free(raw);
        json_free(empty);
    }
    return NULL;
}

/* ---- firing */

typedef struct { char id[80], label[200], device_id[100], action[8]; long long delay; } Fire;

static void *fire_thread(void *arg)
{
    Fire *f = arg;
    char msg[600] = "ok", err[512];
    Json *c, *devs, *d = NULL, *res = NULL, *lm, *e;
    size_t k;

    if (f->delay) sleep((unsigned)f->delay);
    c = cfg();
    devs = jget(c, "devices");
    for (k = 0; k < devs->len; k++) if (!strcmp(sval(devs->items[k], "id", ""), f->device_id)) d = devs->items[k];
    if (!d || !jb(d, "enabled", 0)) snprintf(msg, sizeof(msg), "device missing or disabled");
    else if (direct_power(d, f->action, &res, err, sizeof(err)) != 0) snprintf(msg, sizeof(msg), "%s", err);
    json_free(res);
    json_free(c);
    pthread_mutex_lock(&tmu);
    if (!last_map) last_map = jobj();
    e = jobj();
    jset(e, "time", jint((long long)time(NULL)));
    jset(e, "message", jstr(msg));
    lm = last_map;
    jset(lm, f->id, e);
    pthread_mutex_unlock(&tmu);
    plog("trigger %s (%s %s): %s", f->label[0] ? f->label : f->id, f->device_id, f->action, msg);
    free(f);
    return NULL;
}

static void fire(const Json *t)
{
    pthread_t th;
    pthread_attr_t at;
    Fire *f = calloc(1, sizeof(*f));
    snprintf(f->id, sizeof(f->id), "%s", sval(t, "id", ""));
    snprintf(f->label, sizeof(f->label), "%s", sval(t, "label", ""));
    snprintf(f->device_id, sizeof(f->device_id), "%s", sval(t, "device_id", ""));
    snprintf(f->action, sizeof(f->action), "%s", sval(t, "action", "on"));
    f->delay = py_int_v(jget(t, "delay_s"), 0);
    pthread_attr_init(&at);
    pthread_attr_setdetachstate(&at, PTHREAD_CREATE_DETACHED);
    pthread_attr_setstacksize(&at, 192 * 1024);
    if (pthread_create(&th, &at, fire_thread, f) != 0) free(f);
    pthread_attr_destroy(&at);
}

/* ---- the console lines of the last reading (64-bit hashes): a line that was already there is not news */
#define STORE_MAX 256
static uint64_t seen[STORE_MAX], now_there[STORE_MAX];
static size_t nseen, nnow;

static uint64_t fnv(const char *s)
{
    uint64_t h = 1469598103934665603ULL;
    for (; *s; s++) { h ^= (unsigned char)*s; h *= 1099511628211ULL; }
    return h ? h : 1;
}

static int was_there(uint64_t h) /* also notes it for the next reading */
{
    size_t i;
    int known = 0;
    for (i = 0; i < nseen && !known; i++) known = seen[i] == h;
    for (i = 0; i < nnow && !known; i++) known = now_there[i] == h;
    if (nnow < STORE_MAX) now_there[nnow++] = h;
    return known;
}

static const char *find_tag(const char *msg, char *dev, size_t dsz, char *act)
{
    const char *p = msg;
    while ((p = strstr(p, "OCPM:")) != NULL) {
        const char *q = p + 5, *e = q;
        size_t n;
        while (isalnum((unsigned char)*e) || *e == '_' || *e == '-') e++;
        n = (size_t)(e - q);
        /* regex backtracking: take the longest id such that ':ON'/':OFF' follows */
        while (n >= 1) {
            if (n <= 64 && q[n] == ':' && (!strncmp(q + n + 1, "ON", 2) || !strncmp(q + n + 1, "OFF", 3))) {
                if (n >= dsz) return NULL;
                memcpy(dev, q, n);
                dev[n] = '\0';
                strcpy(act, !strncmp(q + n + 1, "OFF", 3) ? "OFF" : "ON");
                return p;
            }
            n--;
        }
        p += 5;
    }
    return NULL;
}

static void derive_and_fire(const char *pp, const char *ps, int phomed, int homed, int pk, int kerr, int pi, int idle,
                            const Json *events)
{
    const char *evs[6];
    int n = 0, k;
    size_t q;
    if (ps[0] && pp[0] && strcmp(ps, pp)) {
        static char buf[48];
        if (!strcmp(ps, "printing")) evs[n++] = !strcmp(pp, "paused") ? "print_resumed" : "print_started";
        else if (!strcmp(ps, "paused")) evs[n++] = "print_paused";
        else if (!strcmp(ps, "complete") || !strcmp(ps, "cancelled") || !strcmp(ps, "error")) {
            snprintf(buf, sizeof(buf), "print_%s", ps);
            evs[n++] = buf;
        }
    }
    if (homed && !phomed) evs[n++] = "homed";
    if (kerr && !pk) evs[n++] = "klipper_error";
    if (idle && !pi) evs[n++] = "idle";
    for (k = 0; k < n; k++)
        for (q = 0; q < events->len; q++)
            if (!strcmp(sval(events->items[q], "event", ""), evs[k])) fire(events->items[q]);
}

static void *trigger_thread(void *arg)
{
    int primed = 0, have_prev = 0;
    char p_print[32] = "";
    int p_homed = 0, p_kerr = 0, p_idle = 0;
    char last_err[300] = "", where[256] = "";
    (void)arg;
    for (;;) {
        Json *active = jarr(), *all, *events = jarr(), *macro_tr = jarr();
        char err[300] = "", e0[16];
        size_t k;
        int failed = 0;

        sleep(1);
        all = load_triggers(0, e0, sizeof(e0));
        for (k = 0; all && k < all->len; k++)
            if (jb(all->items[k], "enabled", 0)) {
                jpush(active, json_dup(all->items[k]));
                if (is_str(jget(all->items[k], "kind"), "event")) jpush(events, json_dup(all->items[k]));
                else jpush(macro_tr, json_dup(all->items[k]));
            }
        json_free(all);
        if (!active->len) { primed = 0; have_prev = 0; goto next; }

        {
            /* SoC <-> tunneled: the console of the other Klipper has old lines too, and its state is another one */
            char base[256];
            if (moonraker_base(base, sizeof(base), err, sizeof(err)) != 0) { failed = 1; goto fin; }
            if (strcmp(base, where)) { snprintf(where, sizeof(where), "%s", base); primed = 0; have_prev = 0; nseen = 0; }
        }
        if (macro_tr->len || !primed) {
            Json *d = NULL, *store;
            if (mr_call("/server/gcode_store?count=80", NULL, &d, err, sizeof(err)) != 0) { failed = 1; goto fin; }
            store = jget(jget(d, "result"), "gcode_store");
            nnow = 0;
            for (k = 0; store && store->t == J_ARR && k < store->len; k++) {
                Json *e = store->items[k];
                char key[1400], dev[100], act[4];
                double tm = 0;
                size_t q;
                if (!is_str(jget(e, "type"), "response")) continue;
                py_float(jget(e, "time"), 0, &tm);
                {
                    char m[1200];
                    py_str(jget(e, "message"), "None", m, sizeof(m));
                    snprintf(key, sizeof(key), "%.3f|%s", tm, m);
                    if (was_there(fnv(key))) continue;
                    if (primed && find_tag(m, dev, sizeof(dev), act)) {
                        for (q = 0; q < macro_tr->len; q++) {
                            Json *t = macro_tr->items[q];
                            char up[8];
                            snprintf(up, sizeof(up), "%s", sval(t, "action", "on"));
                            str_upper(up);
                            if (!strcmp(sval(t, "device_id", ""), dev) && !strcmp(up, act)) { fire(t); break; }
                        }
                    }
                }
            }
            memcpy(seen, now_there, nnow * sizeof(seen[0]));
            nseen = nnow;
            json_free(d);
        }
        if (events->len || !primed) {
            Json *d = NULL, *s, *ps, *tool, *wh, *it;
            char cur_print[32] = "";
            int homed = 0, kerr = 0, idle = 0;
            if (mr_call("/printer/objects/query?print_stats&toolhead&webhooks&idle_timeout", NULL, &d, err, sizeof(err)) != 0) {
                failed = 1;
                goto fin;
            }
            s = jget(jget(d, "result"), "status");
            ps = s ? jget(s, "print_stats") : NULL;
            tool = s ? jget(s, "toolhead") : NULL;
            wh = s ? jget(s, "webhooks") : NULL;
            it = s ? jget(s, "idle_timeout") : NULL;
            snprintf(cur_print, sizeof(cur_print), "%s", sval(ps, "state", ""));
            {
                char ax[64];
                py_str(tool && jget(tool, "homed_axes") && jtruthy(jget(tool, "homed_axes")) ? jget(tool, "homed_axes") : NULL, "", ax, sizeof(ax));
                homed = strchr(ax, 'x') && strchr(ax, 'y') && strchr(ax, 'z');
            }
            kerr = is_str(wh ? jget(wh, "state") : NULL, "error") || is_str(wh ? jget(wh, "state") : NULL, "shutdown");
            idle = is_str(it ? jget(it, "state") : NULL, "Idle");
            if (primed && have_prev) derive_and_fire(p_print, cur_print, p_homed, homed, p_kerr, kerr, p_idle, idle, events);
            snprintf(p_print, sizeof(p_print), "%s", cur_print);
            p_homed = homed; p_kerr = kerr; p_idle = idle; have_prev = 1;
            json_free(d);
        }
        primed = 1;
    fin:
        if (failed) {
            if (strcmp(err, last_err)) plog("trigger monitor: %s", err);
            snprintf(last_err, sizeof(last_err), "%s", err);
        } else {
            last_err[0] = '\0';
        }
    next:
        json_free(active);
        json_free(events);
        json_free(macro_tr);
    }
    return NULL;
}

/* ------------------------------------------------------------ status blocks */

static Json *soc_status(void)
{
    Json *r = jobj();
    char host[256] = "", ip[64];
    int v6 = 0;
    gethostname(host, sizeof(host) - 1);
    jset(r, "name", jstr("opencreatorsoc.local"));
    jset(r, "hostname", jstr(host));
    if (resolve_cached("opencreatorsoc.local", ip, sizeof(ip), &v6) == 0 && !v6) jset(r, "ip", jstr(ip));
    else jset(r, "ip", jnull());
    return r;
}

static Json *sbc_status(void)
{
    Json *r = jobj();
    char host[256], ip[64], base[100], err[300] = "";
    Json *info = NULL;

    remote_host(host, sizeof(host));
    jset(r, "name", jstr(host));
    if (resolve_sbc_ip(ip, sizeof(ip)) != 0) {
        char m[400];
        snprintf(m, sizeof(m), "%s not resolved", host);
        jset(r, "available", jbool(0));
        jset(r, "ip", jnull());
        jset(r, "moonraker", jbool(0));
        jset(r, "error", jstr(m));
        return r;
    }
    snprintf(base, sizeof(base), "http://%s:7125", ip);
    if (http_json(base, "/server/info", NULL, 3, &info, err, sizeof(err)) != 0) {
        jset(r, "available", jbool(1));
        jset(r, "ip", jstr(ip));
        jset(r, "moonraker", jbool(0));
        jset(r, "error", jstr(err));
        return r;
    }
    {
        Json *res = jget(info, "result"), *ks = res ? jget(res, "klippy_state") : NULL, *hs = jarr(), *d = NULL;
        jset(r, "available", jbool(1));
        jset(r, "ip", jstr(ip));
        jset(r, "moonraker", jbool(1));
        jset(r, "klippy_state", ks ? json_dup(ks) : jstr("unknown"));
        jset(r, "print", jstr("unknown"));
        jset(r, "hotends", hs);
        jset(r, "bed", jnull());
        if (http_json(base, "/printer/objects/list", NULL, 3, &d, err, sizeof(err)) == 0) {
            Json *names = hotends_from_objects(jget(jget(d, "result"), "objects")), *q = NULL, *st;
            char path[1500], qn[200];
            size_t k;
            snprintf(path, sizeof(path), "/printer/objects/query?print_stats&heater_bed");
            for (k = 0; k < names->len; k++) {
                urlquote(names->items[k]->s, qn, sizeof(qn));
                strncat(path, "&", sizeof(path) - strlen(path) - 1);
                strncat(path, qn, sizeof(path) - strlen(path) - 1);
            }
            if (http_json(base, path, NULL, 3, &q, err, sizeof(err)) == 0) {
                Json *x;
                st = jget(jget(q, "result"), "status");
                x = st ? jget(jget(st, "print_stats"), "state") : NULL;
                jset(r, "print", x ? json_dup(x) : jstr("unknown"));
                for (k = 0; k < names->len; k++) {
                    Json *o = st ? jget(st, names->items[k]->s) : NULL, *h = jobj(), *t, *tg;
                    t = o && o->t == J_OBJ ? jget(o, "temperature") : NULL;
                    tg = o && o->t == J_OBJ ? jget(o, "target") : NULL;
                    jset(h, "name", json_dup(names->items[k]));
                    jset(h, "temperature", t ? json_dup(t) : jnull());
                    jset(h, "target", tg ? json_dup(tg) : jnull());
                    jset(h, "available", jbool(o != NULL));
                    jpush(hs, h);
                }
                jset(r, "hotend_count", jint((long long)names->len));
                x = st ? jget(jget(st, "heater_bed"), "temperature") : NULL;
                jset(r, "bed", x ? json_dup(x) : jnull());
            } else {
                jset(r, "query_error", jstr(err));
            }
            json_free(q);
            json_free(names);
        } else {
            jset(r, "query_error", jstr(err));
        }
        json_free(d);
    }
    json_free(info);
    return r;
}

/* ------------------------------------------------------------ LAN-only target check (config validation) */

static int v4_in(uint32_t ip, uint32_t net, int bits)
{
    uint32_t mask = bits == 0 ? 0 : 0xFFFFFFFFu << (32 - bits);
    return (ip & mask) == (net & mask);
}

#define N4(a, b, c, d) (((uint32_t)(a) << 24) | ((uint32_t)(b) << 16) | ((uint32_t)(c) << 8) | (uint32_t)(d))

static int ip_is_lan(const char *ipstr, int v6)
{
    if (!v6) {
        struct in_addr a;
        uint32_t ip;
        if (inet_pton(AF_INET, ipstr, &a) != 1) return 0;
        ip = ntohl(a.s_addr);
        return v4_in(ip, N4(0, 0, 0, 0), 8) || v4_in(ip, N4(10, 0, 0, 0), 8) || v4_in(ip, N4(127, 0, 0, 0), 8) ||
               v4_in(ip, N4(169, 254, 0, 0), 16) || v4_in(ip, N4(172, 16, 0, 0), 12) || v4_in(ip, N4(192, 0, 0, 0), 29) ||
               v4_in(ip, N4(192, 0, 0, 170), 31) || v4_in(ip, N4(192, 0, 2, 0), 24) || v4_in(ip, N4(192, 168, 0, 0), 16) ||
               v4_in(ip, N4(198, 18, 0, 0), 15) || v4_in(ip, N4(198, 51, 100, 0), 24) || v4_in(ip, N4(203, 0, 113, 0), 24) ||
               v4_in(ip, N4(240, 0, 0, 0), 4) || ip == 0xFFFFFFFFu;
    } else {
        struct in6_addr a;
        static const unsigned char loop[16] = {0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1};
        if (inet_pton(AF_INET6, ipstr, &a) != 1) return 0;
        if (!memcmp(&a, loop, 16)) return 1;
        if ((a.s6_addr[0] & 0xFE) == 0xFC) return 1;                           /* fc00::/7 */
        if (a.s6_addr[0] == 0xFE && (a.s6_addr[1] & 0xC0) == 0x80) return 1;   /* fe80::/10 */
        return 0;
    }
}

/* 0 ok, -1 error (err filled). strict=0: unresolvable names are accepted. */
static int lan_check(const char *url, int strict, char *err, size_t esz)
{
    const char *p, *auth, *end, *at, *hs;
    char host[256], ip[64], u80[100];
    size_t n;
    int v6 = 0;

    snprintf(u80, sizeof(u80), "%s", url);
    trunc_chars(u80, 80);
    if (strncasecmp(url, "http://", 7) == 0) p = url + 7;
    else if (strncasecmp(url, "https://", 8) == 0) p = url + 8;
    else { snprintf(err, esz, "Invalid URL: %s", u80); return -1; }
    auth = p;
    end = auth + strcspn(auth, "/?#");
    for (at = end; at > auth && at[-1] != '@'; at--) {}
    hs = (at > auth) ? at : auth;
    if (*hs == '[') {
        const char *e = memchr(hs, ']', (size_t)(end - hs));
        if (!e) { snprintf(err, esz, "Invalid URL: %s", u80); return -1; }
        n = (size_t)(e - hs - 1);
        hs++;
    } else {
        const char *c = memchr(hs, ':', (size_t)(end - hs));
        n = (size_t)((c ? c : end) - hs);
    }
    if (n == 0 || n >= sizeof(host)) { snprintf(err, esz, "Invalid URL: %s", u80); return -1; }
    memcpy(host, hs, n);
    host[n] = '\0';
    for (n = 0; host[n]; n++) host[n] = (char)tolower((unsigned char)host[n]);
    if (resolve_cached(host, ip, sizeof(ip), &v6) != 0) {
        if (strict) { snprintf(err, esz, "Cannot resolve %s", host); return -1; }
        return 0;
    }
    if (!ip_is_lan(ip, v6)) { snprintf(err, esz, "Only LAN addresses are allowed: %s", host); return -1; }
    return 0;
}

static void addr_of(const char *a_in, char *out, size_t sz) /* Python addr({'address':...}) */
{
    char a[600];
    size_t n;
    snprintf(a, sizeof(a), "%s", a_in);
    str_trim(a);
    n = strlen(a);
    while (n && a[n - 1] == '/') a[--n] = '\0';
    if (!a[0] || starts_with(a, "http://") || starts_with(a, "https://")) snprintf(out, sz, "%s", a);
    else snprintf(out, sz, "http://%s", a);
}

/* ------------------------------------------------------------ web server */

typedef struct {
    int fd;
    char method[16], path[2048];
    char origin[256], host[256], ctype[128];
    long clen;
    char *body;
    size_t blen;
    int too_big;
} Req;

static int write_all(int fd, const char *p, size_t n)
{
    while (n) {
        ssize_t w = send(fd, p, n, MSG_NOSIGNAL);
        if (w < 0) { if (errno == EINTR) continue; return -1; }
        p += w;
        n -= (size_t)w;
    }
    return 0;
}

static void send_raw(Req *rq, int code, const char *ctype, const char *body, size_t len)
{
    char head[600];
    int n = snprintf(head, sizeof(head),
                     "HTTP/1.0 %d %s\r\nContent-Type: %s\r\nContent-Length: %zu\r\nX-Content-Type-Options: nosniff\r\n"
                     "Cache-Control: no-store\r\n\r\n", code, http_reason(code == 200 ? 0 : code), ctype, len);
    if (code == 200) n = snprintf(head, sizeof(head),
                     "HTTP/1.0 200 OK\r\nContent-Type: %s\r\nContent-Length: %zu\r\nX-Content-Type-Options: nosniff\r\n"
                     "Cache-Control: no-store\r\n\r\n", ctype, len);
    if (write_all(rq->fd, head, (size_t)n) == 0 && len) write_all(rq->fd, body, len);
}

static void send_json(Req *rq, int code, Json *j)
{
    char *b = json_dump(j, -1, 1, NULL);
    send_raw(rq, code, "application/json; charset=utf-8", b, strlen(b));
    free(b);
    json_free(j);
}

static void send_fail(Req *rq, int code, const char *msg)
{
    Json *j = jobj();
    jset(j, "ok", jbool(0));
    jset(j, "error", jstr(msg));
    send_json(rq, code, j);
}

static int hdr(const char *line, const char *name, char *out, size_t sz)
{
    size_t n = strlen(name);
    if (strncasecmp(line, name, n) != 0 || line[n] != ':') return 0;
    snprintf(out, sz, "%s", line + n + 1);
    str_trim(out);
    return 1;
}

#define MAX_BODY (256 * 1024)

static int read_request(Req *rq)
{
    char *buf = malloc(16385), *end = NULL, *line, *save = NULL;
    size_t have = 0, hdr_len, extra;
    struct timeval tv = {10, 0};
    int first = 1;

    setsockopt(rq->fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(rq->fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
    if (!buf) return -1;
    while (have < 16384) {
        ssize_t r = recv(rq->fd, buf + have, 16384 - have, 0);
        if (r <= 0) { free(buf); return -1; }
        have += (size_t)r;
        buf[have] = '\0';
        if ((end = strstr(buf, "\r\n\r\n"))) break;
    }
    if (!end) { free(buf); return -1; }
    *end = '\0';
    hdr_len = (size_t)(end - buf) + 4;
    extra = have - hdr_len;
    for (line = strtok_r(buf, "\r\n", &save); line; line = strtok_r(NULL, "\r\n", &save)) {
        char tmp[64];
        if (first) {
            char *s1 = strchr(line, ' '), *s2, *q;
            first = 0;
            if (!s1) { free(buf); return -1; }
            *s1++ = '\0';
            s2 = strchr(s1, ' ');
            if (!s2) { free(buf); return -1; }
            *s2 = '\0';
            snprintf(rq->method, sizeof(rq->method), "%s", line);
            snprintf(rq->path, sizeof(rq->path), "%s", s1);
            q = strchr(rq->path, '?');
            if (q) *q = '\0';
            continue;
        }
        if (hdr(line, "Origin", rq->origin, sizeof(rq->origin))) continue;
        if (hdr(line, "Host", rq->host, sizeof(rq->host))) continue;
        if (hdr(line, "Content-Type", rq->ctype, sizeof(rq->ctype))) continue;
        if (hdr(line, "Content-Length", tmp, sizeof(tmp))) rq->clen = atol(tmp);
    }
    if (rq->clen > MAX_BODY || rq->clen < 0) rq->too_big = 1;
    else if (rq->clen > 0) {
        size_t need = (size_t)rq->clen;
        rq->body = malloc(need + 1);
        if (!rq->body) { free(buf); return -1; }
        if (extra > need) extra = need;
        memcpy(rq->body, buf + hdr_len, extra);
        rq->blen = extra;
        while (rq->blen < need) {
            ssize_t r = recv(rq->fd, rq->body + rq->blen, need - rq->blen, 0);
            if (r <= 0) break;
            rq->blen += (size_t)r;
        }
        rq->body[rq->blen] = '\0';
    }
    free(buf);
    return 0;
}

static int origin_ok(const Req *rq)
{
    const char *p;
    char nl[300];
    size_t n;
    if (!rq->origin[0]) return 1;
    p = strstr(rq->origin, "://");
    if (!p) return 0;
    p += 3;
    n = strcspn(p, "/?#");
    if (n >= sizeof(nl)) return 0;
    memcpy(nl, p, n);
    nl[n] = '\0';
    return strcasecmp(nl, rq->host) == 0;
}

static Json *find_device(const Json *devs, const Json *data)
{
    char ident[300];
    Json *a = jget(data, "device_id"), *b = jget(data, "id");
    size_t k;
    py_str(a && jtruthy(a) ? a : (b && jtruthy(b) ? b : NULL), "", ident, sizeof(ident));
    for (k = 0; k < devs->len; k++)
        if (!strcmp(sval(devs->items[k], "id", ""), ident) || !strcmp(sval(devs->items[k], "name", ""), ident))
            return devs->items[k];
    return NULL;
}

static void handle_get(Req *rq)
{
    const char *r = rq->path;
    if (!strcmp(r, "/")) {
        char p[800];
        size_t len;
        char *t;
        snprintf(p, sizeof(p), "%s/web/index.html", ROOT);
        t = read_file(p, &len, 8 << 20);
        if (!t) { send_fail(rq, 500, "index.html missing"); return; }
        send_raw(rq, 200, "text/html; charset=utf-8", t, len);
        free(t);
        return;
    }
    if (!strcmp(r, "/api/macros")) {
        Json *d = NULL, *res = jobj(), *names = jarr(), *objs;
        char err[300];
        size_t k, n = 0;
        const char **tmp;
        if (mr_call("/printer/objects/list", NULL, &d, err, sizeof(err)) != 0) {
            json_free(res); json_free(names);
            send_fail(rq, 502, err);
            return;
        }
        objs = jget(jget(d, "result"), "objects");
        tmp = calloc(objs && objs->t == J_ARR ? objs->len + 1 : 1, sizeof(char *));
        for (k = 0; objs && objs->t == J_ARR && k < objs->len; k++) {
            const char *o = objs->items[k]->t == J_STR ? objs->items[k]->s : "";
            if (starts_with(o, "gcode_macro ") && o[12] != '_') {
                size_t q;
                int dup = 0;
                for (q = 0; q < n; q++) if (!strcmp(tmp[q], o + 12)) dup = 1;
                if (!dup) tmp[n++] = o + 12;
            }
        }
        {
            size_t i, j;
            for (i = 0; i < n; i++)
                for (j = i + 1; j < n; j++) {
                    /* Python sorts by code point: byte order of UTF-8 is identical */
                    if (strcmp(tmp[j], tmp[i]) < 0) { const char *t = tmp[i]; tmp[i] = tmp[j]; tmp[j] = t; }
                }
        }
        for (k = 0; k < n; k++) jpush(names, jstr(tmp[k]));
        free(tmp);
        json_free(d);
        jset(res, "ok", jbool(1));
        jset(res, "macros", names);
        send_json(rq, 200, res);
        return;
    }
    if (!strcmp(r, "/api/triggers")) {
        Json *res = jobj(), *evs = jarr(), *st = jobj(), *tr;
        char e0[16];
        size_t k;
        tr = load_triggers(0, e0, sizeof(e0));
        for (k = 0; EVENT_IDS[k]; k++) {
            Json *e = jobj();
            jset(e, "id", jstr(EVENT_IDS[k]));
            jset(e, "label", jstr(EVENT_LABELS[k]));
            jpush(evs, e);
        }
        pthread_mutex_lock(&tmu);
        jset(st, "state", jstr(ts_state));
        jset(st, "message", jstr(ts_message));
        jset(st, "time", jint(ts_time));
        jset(res, "ok", jbool(1));
        jset(res, "triggers", tr ? tr : jarr());
        jset(res, "events", evs);
        jset(res, "status", st);
        jset(res, "last", last_map ? json_dup(last_map) : jobj());
        pthread_mutex_unlock(&tmu);
        send_json(rq, 200, res);
        return;
    }
    if (!strcmp(r, "/api/config")) {
        Json *c = cfg(), *devs = jget(c, "devices"), *m = jarr();
        size_t k;
        for (k = 0; k < devs->len; k++) jpush(m, mask_device(devs->items[k]));
        jset(c, "devices", m);
        send_json(rq, 200, c);
        return;
    }
    if (!strcmp(r, "/api/screen")) { send_json(rq, 200, hs_shown()); return; }
    if (!strcmp(r, "/api/status")) {
        Json *c = cfg(), *devs = jget(c, "devices"), *res = jobj(), *md = jarr(), *def, *empty = jobj();
        size_t k;
        def = default_device();
        jset(res, "version", jstr(VERSION));
        jset(res, "mode", jstr(current_mode()));
        jset(res, "soc", soc_status());
        jset(res, "printer", printer_status(devs->len ? devs->items[0] : def));
        jset(res, "sbc", sbc_status());
        for (k = 0; k < devs->len; k++) jpush(md, mask_device(devs->items[k]));
        jset(res, "devices", md);
        jset(res, "energy", load_json(STATE_FILE, empty));
        json_free(def);
        json_free(empty);
        json_free(c);
        send_json(rq, 200, res);
        return;
    }
    {
        Json *j = jobj();
        jset(j, "error", jstr("not found"));
        send_json(rq, 404, j);
    }
}

/* ------------------------------------------------------------ the page on the touchscreen: the devices the user ticked */

#define LOOK_EVERY 15.0         /* s: each look starts a Python, for all the devices together */

typedef struct { char id[100], state[12], said[170]; double at, said_until; int busy; } Look;
static Look *looks;             /* never shrinks, one for each id */
static size_t nlooks;
static int looking;
static pthread_mutex_t look_mu = PTHREAD_MUTEX_INITIALIZER;

static double mono_s(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + ts.tv_nsec / 1e9;
}

/* caller holds look_mu */
static Look *look_of(const char *id)
{
    size_t k;
    Look *l;
    for (k = 0; k < nlooks; k++) if (!strcmp(looks[k].id, id)) return &looks[k];
    l = realloc(looks, (nlooks + 1) * sizeof(*l));
    if (!l) return NULL;
    looks = l;
    l = &looks[nlooks++];
    memset(l, 0, sizeof(*l));
    snprintf(l->id, sizeof(l->id), "%s", id);
    snprintf(l->state, sizeof(l->state), "unknown");
    l->at = -1e9;
    return l;
}

static const char *only_way(const Json *d)
{
    const char *t = sval(d, "device_type", "");
    return !strcmp(t, "wol") ? "on" : !strcmp(t, "shutdown_host") ? "off" : "";
}

/* copies of the ticked devices that are still there */
static Json *screen_devices(void)
{
    Json *c = cfg(), *devs = jget(c, "devices"), *ids = hs_items(), *out = jarr();
    size_t k, q;
    for (k = 0; k < ids->len; k++)
        for (q = 0; q < devs->len; q++)
            if (!strcmp(sval(devs->items[q], "id", ""), ids->items[k]->s)) { jpush(out, json_dup(devs->items[q])); break; }
    json_free(ids);
    json_free(c);
    return out;
}

/* asks the devices; skip: not those being switched */
static void look_at(const Json *devices, int skip)
{
    Json *job = jobj(), *r = NULL;
    char err[300];
    size_t k;
    double from = mono_s();
    int ok;
    jset(job, "cmd", jstr("states"));
    jset(job, "devices", json_dup(devices));
    ok = helper_call(job, &r, err, sizeof(err), 40) == 0;
    json_free(job);
    pthread_mutex_lock(&look_mu);
    for (k = 0; k < devices->len; k++) {
        const char *id = sval(devices->items[k], "id", "");
        Look *l = look_of(id);
        if (!l || (skip && (l->busy || l->at > from))) continue;     /* switched meanwhile */
        snprintf(l->state, sizeof(l->state), "%s", ok ? sval(r, id, "unknown") : "unknown");
        l->at = mono_s();
    }
    pthread_mutex_unlock(&look_mu);
    json_free(r);
}

static void *look_thread(void *arg)
{
    Json *devices = arg;
    look_at(devices, 1);
    json_free(devices);
    pthread_mutex_lock(&look_mu);
    looking = 0;
    pthread_mutex_unlock(&look_mu);
    return NULL;
}

static int spawn_arg(void *(*fn)(void *), void *arg, size_t stack)
{
    pthread_t t;
    pthread_attr_t at;
    int r;
    pthread_attr_init(&at);
    pthread_attr_setdetachstate(&at, PTHREAD_CREATE_DETACHED);
    pthread_attr_setstacksize(&at, stack);
    r = pthread_create(&t, &at, fn, arg);
    pthread_attr_destroy(&at);
    return r;
}

typedef struct { Json *device; char action[4]; } Switch;

static void *switch_thread(void *arg)
{
    Switch *s = arg;
    const char *id = sval(s->device, "id", "");
    char err[1024] = "";
    Json *r = NULL, *one = jarr();
    Look *l;
    if (direct_power(s->device, s->action, &r, err, sizeof(err)) != 0) {
        if (!err[0]) snprintf(err, sizeof(err), "it did not work");
    } else sleep(1);
    json_free(r);
    plog("touchscreen: %s %s%s%.300s", id, s->action, err[0] ? ": " : "", err);
    jpush(one, json_dup(s->device));
    look_at(one, 0);                                    /* as it is now, before the page is told it is done */
    pthread_mutex_lock(&look_mu);
    if ((l = look_of(id))) {
        l->busy = 0;
        snprintf(l->said, sizeof(l->said), "%.160s", err);
        l->said_until = mono_s() + 8;
    }
    pthread_mutex_unlock(&look_mu);
    json_free(one);
    json_free(s->device);
    free(s);
    return NULL;
}

static int screen_switch(const Json *devices, const Json *asked, char *err, size_t esz)
{
    const char *id = jstr_or(asked, "id", ""), *action, *way;
    const Json *on = jget(asked, "on"), *d = NULL;
    size_t k;
    Look *l;
    Switch *s;
    for (k = 0; k < devices->len; k++) if (!strcmp(sval(devices->items[k], "id", ""), id)) d = devices->items[k];
    if (!d || !on || on->t != J_BOOL) { snprintf(err, esz, "not one of the devices"); return -1; }
    action = on->b ? "on" : "off";
    way = only_way(d);
    if (way[0] && strcmp(way, action)) { snprintf(err, esz, "this device cannot do that"); return -1; }
    pthread_mutex_lock(&look_mu);
    l = look_of(id);
    if (!l || l->busy) { pthread_mutex_unlock(&look_mu); return 0; }
    for (k = 0; k < nlooks; k++) looks[k].said[0] = '\0';
    l->busy = 1;
    pthread_mutex_unlock(&look_mu);
    s = calloc(1, sizeof(*s));
    if (s) {
        s->device = json_dup(d);
        snprintf(s->action, sizeof(s->action), "%s", action);
    }
    if (!s || spawn_arg(switch_thread, s, 192 * 1024) != 0) {
        if (s) { json_free(s->device); free(s); }
        pthread_mutex_lock(&look_mu);
        if ((l = look_of(id))) l->busy = 0;
        pthread_mutex_unlock(&look_mu);
        snprintf(err, esz, "no memory");
        return -1;
    }
    return 0;
}

/* What the page of HappyScreen can ask: only for the devices that were ticked. */
static Json *screen_answer(const char *method, const Json *asked, char *err, size_t esz)
{
    Json *devices = screen_devices(), *r, *list;
    char label[48];
    double t = mono_s();
    size_t k;
    int due = 0;
    if (!strcmp(method, "switch")) {
        if (screen_switch(devices, asked, err, esz) != 0) { json_free(devices); return NULL; }
    } else if (strcmp(method, "state") && strcmp(method, "buttons")) {
        snprintf(err, esz, "unknown request");
        json_free(devices);
        return NULL;
    }
    r = jobj();
    list = jarr();
    hs_label(label, sizeof(label));
    jset(r, "buttons", jstr(label));
    pthread_mutex_lock(&look_mu);
    for (k = 0; k < devices->len; k++) {
        const char *id = sval(devices->items[k], "id", "");
        Look *l = look_of(id);
        Json *d = jobj();
        jset(d, "id", jstr(id));
        jset(d, "state", jstr(l ? l->state : "unknown"));
        jset(d, "busy", jbool(l && l->busy));
        jset(d, "said", jstr(l && t < l->said_until ? l->said : ""));
        jpush(list, d);
        if (l && !l->busy && t - l->at >= (jget(asked, "opened") ? 3.0 : LOOK_EVERY)) due = 1;
    }
    if (due && !looking && strcmp(method, "buttons")) looking = 1;      /* the page is open */
    else due = 0;
    pthread_mutex_unlock(&look_mu);
    jset(r, "devices", list);
    if (due) {
        Json *copy = json_dup(devices);
        if (spawn_arg(look_thread, copy, 192 * 1024) != 0) {
            json_free(copy);
            pthread_mutex_lock(&look_mu);
            looking = 0;
            pthread_mutex_unlock(&look_mu);
        }
    }
    if (!strcmp(method, "buttons")) {
        Json *items = jarr();
        for (k = 0; k < devices->len; k++) {
            const Json *d = devices->items[k];
            Json *i = jobj();
            const char *text = sval(d, "label", "");
            char cut[240];
            snprintf(cut, sizeof(cut), "%.230s", text[0] ? text : sval(d, "name", ""));
            trunc_chars(cut, 60);
            jset(i, "id", jstr(sval(d, "id", "")));
            jset(i, "text", jstr(cut));
            jset(i, "only", jstr(only_way(d)));
            jpush(items, i);
        }
        jset(r, "items", items);
    }
    json_free(devices);
    return r;
}

static int screen_valid(const char *id)
{
    Json *c = cfg(), *devs = jget(c, "devices");
    size_t k;
    int ok = 0;
    for (k = 0; k < devs->len; k++) if (!strcmp(sval(devs->items[k], "id", ""), id)) ok = 1;
    json_free(c);
    return ok;
}

static int screen_moonraker(char *url, size_t sz)
{
    char err[300];
    return moonraker_base(url, sz, err, sizeof(err));
}

static void screen_log(const char *text) { plog("%s", text); }

static const char *CFG_ACTIONS[] = {"none", "on", "off", NULL};

static void handle_post(Req *rq)
{
    const char *r = rq->path;
    char err[1200] = "";
    Json *data = NULL, *c = NULL, *saved;

    if (!origin_ok(rq)) { send_fail(rq, 403, "Cross-origin request refused"); return; }
    {
        char ct[128], *sc;
        snprintf(ct, sizeof(ct), "%s", rq->ctype);
        sc = strchr(ct, ';');
        if (sc) *sc = '\0';
        str_trim(ct);
        str_lower(ct);
        if (strcmp(ct, "application/json")) { send_fail(rq, 403, "Content-Type must be application/json"); return; }
    }
    if (rq->too_big) { send_fail(rq, 400, "Invalid request size"); return; }
    if (!rq->body || !rq->blen) data = jobj();
    else data = json_parse(rq->body, rq->blen, err, sizeof(err));
    if (!data) { send_fail(rq, 400, err); return; }
    if (data->t != J_OBJ) {
        send_fail(rq, 400, "'list' object has no attribute 'get'");
        json_free(data);
        return;
    }
    c = cfg();
    saved = jget(c, "devices");

    if (!strcmp(r, "/api/screen")) {
        Json *on = jget(data, "on"), *had = hs_items(), *res;
        if (on && on->t == J_BOOL && on->b && !had->len && !jget(data, "items")) {       /* the first time: every device */
            Json *all = jarr();
            size_t k;
            for (k = 0; k < saved->len && k < HS_MOST; k++) jpush(all, jstr(sval(saved->items[k], "id", "")));
            jset(data, "items", all);
        }
        json_free(had);
        res = hs_set(data, err, sizeof(err));
        if (res) send_json(rq, 200, res);
        else send_fail(rq, 400, err);
        goto done;
    }
    if (!strcmp(r, "/api/discover") || !strcmp(r, "/api/test")) {
        Json *dev, *raw = jget(data, "device"), *res = NULL;
        int own = 0;
        if (raw && raw->t == J_OBJ) {
            dev = normalize_device(raw, 0);
            merge_secrets(dev, saved);
            own = 1;
        } else {
            dev = find_device(saved, data);
            if (!dev) { send_fail(rq, 400, "Device not found: save it first"); goto done; }
        }
        if (helper_device(!strcmp(r, "/api/test") ? "status" : "discover", dev, NULL, &res, err, sizeof(err), 90) != 0)
            send_fail(rq, 400, err);
        else send_json(rq, 200, res);
        if (own) json_free(dev);
        goto done;
    }
    if (!strcmp(r, "/api/config")) {
        Json *devices = jget(data, "devices"), *norm = jarr(), *ids = jobj(), *names = jobj();
        size_t k, q;
        if (!devices || devices->t != J_ARR) { send_fail(rq, 400, "devices must be a list"); json_free(norm); json_free(ids); json_free(names); goto done; }
        for (k = 0; k < devices->len; k++) {
            Json *d = normalize_device(devices->items[k], (int)k), *p;
            const char *nm, *id;
            merge_secrets(d, saved);
            jpush(norm, d);
            nm = sval(d, "name", "");
            id = sval(d, "id", "");
            if (!regex_id(nm, 1, 48, 0)) { snprintf(err, sizeof(err), "Invalid power device name: %s", nm); goto cfg_bad; }
            if (jget(ids, id)) { snprintf(err, sizeof(err), "Duplicate device ID: %s", id); goto cfg_bad; }
            if (jget(names, nm)) { snprintf(err, sizeof(err), "Duplicate power device name: %s", nm); goto cfg_bad; }
            if (!in_list(MODES, sval(d, "automation_mode", ""))) { snprintf(err, sizeof(err), "Invalid automation mode"); goto cfg_bad; }
            {
                static const char *const keys[] = {"startup_action", "print_start_action", "print_finished_action", NULL};
                const char *const *kk;
                for (kk = keys; *kk; kk++)
                    if (!in_list(CFG_ACTIONS, sval(d, *kk, ""))) { snprintf(err, sizeof(err), "Invalid %s", *kk); goto cfg_bad; }
            }
            p = jget(d, "params");
            for (q = 0; p && q < p->len; q++) {
                const char *key = p->keys[q];
                char val[800], u[900];
                py_str(p->items[q], "", val, sizeof(val));
                str_trim(val);
                if (!strcmp(key, "broker") && val[0]) {
                    snprintf(u, sizeof(u), "http://%s", val);
                    if (lan_check(u, 0, err, sizeof(err)) != 0) goto cfg_bad;
                }
                {
                    size_t kl = strlen(key);
                    int is_url = kl >= 4 && !strcmp(key + kl - 4, "_url");
                    if ((is_url || !strcmp(key, "address") || !strcmp(key, "meter_url")) && val[0]) {
                        if (!strcmp(key, "address")) addr_of(val, u, sizeof(u));
                        else snprintf(u, sizeof(u), "%s", val);
                        if (lan_check(u, 0, err, sizeof(err)) != 0) goto cfg_bad;
                    }
                }
            }
            jset(ids, id, jbool(1));
            jset(names, nm, jbool(1));
        }
        save_devices(norm);
        {
            Json *ok = jobj();
            jset(ok, "ok", jbool(1));
            jset(ok, "message", jstr("Device configuration saved."));
            send_json(rq, 200, ok);
        }
        json_free(norm); json_free(ids); json_free(names);
        goto done;
    cfg_bad:
        send_fail(rq, 400, err);
        json_free(norm); json_free(ids); json_free(names);
        goto done;
    }
    if (!strcmp(r, "/api/triggers")) {
        Json *nw = sanitize_triggers(jget(data, "triggers"), saved, 1, err, sizeof(err)), *ok;
        if (!nw) { send_fail(rq, 400, err); goto done; }
        if (nw->len > 50) { json_free(nw); send_fail(rq, 400, "Too many triggers"); goto done; }
        save_triggers(nw, NULL);
        apply_triggers_async(nw);
        ok = jobj();
        jset(ok, "ok", jbool(1));
        jset(ok, "message", jstr("Triggers saved, updating the macros\xe2\x80\xa6"));
        jset(ok, "triggers", nw);
        send_json(rq, 200, ok);
        goto done;
    }
    if (!strcmp(r, "/api/action")) {
        Json *dev = find_device(saved, data), *res = NULL;
        char action[64];
        if (!dev) { send_fail(rq, 400, "Device not found: save it first"); goto done; }
        py_str(jget(data, "action"), "", action, sizeof(action));
        if (direct_power(dev, action, &res, err, sizeof(err)) != 0) send_fail(rq, 400, err);
        else send_json(rq, 200, res);
        goto done;
    }
    if (!strcmp(r, "/api/delete")) {
        char ident[300];
        Json *kept = jarr(), *ok;
        size_t k;
        int gone;
        py_str(jget(data, "device_id") && jtruthy(jget(data, "device_id")) ? jget(data, "device_id") : NULL, "", ident, sizeof(ident));
        for (k = 0; k < saved->len; k++)
            if (strcmp(sval(saved->items[k], "id", ""), ident)) jpush(kept, json_dup(saved->items[k]));
        if (kept->len == saved->len) { json_free(kept); send_fail(rq, 400, "Device not found"); goto done; }
        save_devices(kept);
        gone = remove_triggers_for_device(ident);
        ok = jobj();
        jset(ok, "ok", jbool(1));
        jset(ok, "message", jstr(gone ? "Device deleted. Its triggers were removed and the macros are being cleaned."
                                      : "Device deleted."));
        send_json(rq, 200, ok);
        json_free(kept);
        goto done;
    }
    {
        Json *j = jobj();
        jset(j, "error", jstr("not found"));
        send_json(rq, 404, j);
    }
done:
    json_free(data);
    json_free(c);
}

static int active_conns;
static pthread_mutex_t conn_mu = PTHREAD_MUTEX_INITIALIZER;

static void *conn_thread(void *arg)
{
    Req rq;
    memset(&rq, 0, sizeof(rq));
    rq.fd = (int)(intptr_t)arg;
    if (read_request(&rq) == 0) {
        if (!strcmp(rq.method, "GET")) handle_get(&rq);
        else if (!strcmp(rq.method, "POST")) handle_post(&rq);
        else send_fail(&rq, 400, "Unsupported method");
    }
    free(rq.body);
    shutdown(rq.fd, SHUT_RDWR);
    close(rq.fd);
    pthread_mutex_lock(&conn_mu);
    active_conns--;
    pthread_mutex_unlock(&conn_mu);
    return NULL;
}

static void on_term(int sig) { (void)sig; _exit(0); }

static void spawn(void *(*fn)(void *), size_t stack)
{
    pthread_t t;
    pthread_attr_t at;
    pthread_attr_init(&at);
    pthread_attr_setdetachstate(&at, PTHREAD_CREATE_DETACHED);
    pthread_attr_setstacksize(&at, stack);
    if (pthread_create(&t, &at, fn, NULL) != 0) LOGE("pthread_create failed: %s", strerror(errno));
    pthread_attr_destroy(&at);
}

int main(void)
{
    char exe[512], oc[400];
    ssize_t n;
    const char *d;
    int ls, one = 1;
    struct sockaddr_in sa;
    pthread_mutexattr_t ma;

    pthread_mutexattr_init(&ma);
    pthread_mutexattr_settype(&ma, PTHREAD_MUTEX_RECURSIVE);
    pthread_mutex_init(&file_mu, &ma);

    d = getenv("OC_PLUGIN_ROOT");
    if (d && *d) snprintf(ROOT, sizeof(ROOT), "%s", d);
    else {
        char *s;
        n = readlink("/proc/self/exe", exe, sizeof(exe) - 1);
        if (n <= 0) return 1;
        exe[n] = '\0';
        if ((s = strrchr(exe, '/'))) *s = '\0';
        if ((s = strrchr(exe, '/'))) *s = '\0';
        snprintf(ROOT, sizeof(ROOT), "%s", exe);
    }
    snprintf(oc, sizeof(oc), "%s", envd("OC_ROOT", "/usr/data/opencreator"));
    snprintf(OC_DIR, sizeof(OC_DIR), "%s", oc);
    {
        char tmp[700];
        snprintf(tmp, sizeof(tmp), "%s/opencreator_power_manager_data", oc);
        snprintf(DATA, sizeof(DATA), "%s", envd("OC_PM_DATA", tmp));
        snprintf(tmp, sizeof(tmp), "%s/tunneled/tunneled.sh", oc);
        snprintf(MODE_MARKER, sizeof(MODE_MARKER), "%s", envd("OC_TUNNELED_SCRIPT", tmp));
        snprintf(tmp, sizeof(tmp), "%s/api-server.json", oc);
        snprintf(API_CONFIG, sizeof(API_CONFIG), "%s", envd("OC_API_CONFIG", tmp));
    }
    snprintf(CFG_FILE, sizeof(CFG_FILE), "%s/config.json", DATA);
    snprintf(STATE_FILE, sizeof(STATE_FILE), "%s/state.json", DATA);
    snprintf(TRIG_FILE, sizeof(TRIG_FILE), "%s/triggers.json", DATA);
    snprintf(HELPER, sizeof(HELPER), "%s/app/pm_helper.py", ROOT);
    {
        const char *p = envd("OC_PM_PYTHON", "/usr/data/python-hf/bin/python3");
        if (access(p, X_OK) != 0 && access("/usr/prog/Python-3.8.2/bin/python3", X_OK) == 0)
            p = "/usr/prog/Python-3.8.2/bin/python3";
        snprintf(PY, sizeof(PY), "%s", p);
    }
    snprintf(LOG_FILE, sizeof(LOG_FILE), "%s", envd("OC_PM_LOG", "/tmp/opencreator-power-manager.log"));
    ENV_MR[0] = '\0';
    if (getenv("OC_MOONRAKER_URL") && *getenv("OC_MOONRAKER_URL")) {
        size_t l;
        snprintf(ENV_MR, sizeof(ENV_MR), "%s", getenv("OC_MOONRAKER_URL"));
        l = strlen(ENV_MR);
        while (l && ENV_MR[l - 1] == '/') ENV_MR[--l] = '\0';
    }
    PORT = atoi(envd("OC_PM_PORT", "8890"));
    mkdir_p(DATA, 0755);
    log_open(LOG_FILE);
    signal(SIGTERM, on_term);
    signal(SIGINT, on_term);

    {
        struct stat st;
        if (stat(CFG_FILE, &st) != 0) {
            Json *def = default_config_raw();
            save_json(CFG_FILE, def);
            json_free(def);
        }
    }
    {
        char err[300];
        Json *names = discover_hotends(1, err, sizeof(err));
        if (names) {
            SB sb;
            size_t k;
            sb_init(&sb);
            for (k = 0; k < names->len; k++) sb_addf(&sb, "%s%s", k ? ", " : "", names->items[k]->s);
            printf("OpenCreator Power Manager: detected hotends: %s\n", sb.p ? sb.p : "");
            sb_free(&sb);
            json_free(names);
        } else {
            printf("OpenCreator Power Manager: hotend discovery failed: %s\n", err);
        }
        fflush(stdout);
    }
    spawn(worker_thread, 256 * 1024);
    spawn(trigger_thread, 256 * 1024);
    spawn(retry_thread, 192 * 1024);
    {
        static HsConf hs = {"opencreator_power_manager", "oc-power-manager-screen", "oc_power_manager", VERSION, DATA, NULL,
                            screen_moonraker, screen_valid, screen_answer, screen_log};
        hs.root = OC_DIR;
        hs_start(&hs);
    }

    ls = socket(AF_INET, SOCK_STREAM, 0);
    setsockopt(ls, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    memset(&sa, 0, sizeof(sa));
    sa.sin_family = AF_INET;
    sa.sin_addr.s_addr = htonl(INADDR_ANY);
    sa.sin_port = htons((uint16_t)PORT);
    if (bind(ls, (struct sockaddr *)&sa, sizeof(sa)) != 0 || listen(ls, 16) != 0) {
        fprintf(stderr, "cannot listen on port %d: %s\n", PORT, strerror(errno));
        return 1;
    }
    LOGI("OpenCreator Power Manager %s started on port %d", VERSION, PORT);
    for (;;) {
        int fd = accept(ls, NULL, NULL), busy;
        pthread_t t;
        pthread_attr_t at;
        if (fd < 0) { if (errno != EINTR && errno != ECONNABORTED) sleep(1); continue; }
        pthread_mutex_lock(&conn_mu);
        busy = active_conns >= 24;
        if (!busy) active_conns++;
        pthread_mutex_unlock(&conn_mu);
        if (busy) { close(fd); continue; }
        pthread_attr_init(&at);
        pthread_attr_setdetachstate(&at, PTHREAD_CREATE_DETACHED);
        pthread_attr_setstacksize(&at, 192 * 1024);
        if (pthread_create(&t, &at, conn_thread, (void *)(intptr_t)fd) != 0) {
            pthread_mutex_lock(&conn_mu);
            active_conns--;
            pthread_mutex_unlock(&conn_mu);
            close(fd);
        }
        pthread_attr_destroy(&at);
    }
}
