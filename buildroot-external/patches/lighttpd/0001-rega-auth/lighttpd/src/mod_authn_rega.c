/*
 * mod_authn_rega.c
 *
 * Copyright (C) 2018-2022 eQ-3 Entwicklung GmbH
 * Author: Christian Niclaus
 *
 * Licensed under Apache-2.0
 *
 * 1.0: initial release
 * 1.1: lighttpd 1.4.58+ compatibility <mail@jens-maus.de>
 * 1.2: lighttpd 1.4.61+ compatibility <mail@jens-maus.de>
 * 1.3: minor loopback optimizations <gstrauss@gluelogic.com>
 * 1.4: level of the user of a session needed for a request
 *      (auth.rega.session-level) <mail@jens-maus.de>
 */

#include "base.h"
#include "plugin.h"
#include "mod_auth_api.h"
#include "log.h"
#include "response.h"

#include <errno.h>
#include <string.h>
#include <unistd.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <arpa/inet.h>

/* port of the authenticator service of ReGaHss, used if none is configured */
#define REGA_AUTH_PORT_DEFAULT 1998

/* longest id of a session asked for (ReGaHss creates ids of 10 characters) */
#define REGA_SESSION_ID_MAX 32

typedef struct {
    int auth_rega_port;
    const array *session_level;
} plugin_config;

typedef struct {
    PLUGIN_DATA;
    plugin_config defaults;
    plugin_config conf;
} plugin_data;

static handler_t mod_authn_rega_basic(request_st *r, void *p_d, const http_auth_require_t *require, const buffer *username, const char *pw);
static int mod_authn_rega_checkAuth(int port, const char* user, const char* pass, log_error_st *errh);
static void mod_authn_rega_sendMsg(const char* msg, const int msgLength, const int regaPort, char* answer, int* answerLength, log_error_st *errh);
static int mod_authn_rega_sessionLevel(int port, const char* sid, log_error_st *errh);

INIT_FUNC(mod_authn_rega_init) {
    static http_auth_backend_t http_auth_backend_rega =
      { "rega", mod_authn_rega_basic, NULL/*mod_authn_rega_digest*/, NULL };
    plugin_data *p = calloc(1, sizeof(*p));

    /* register http_auth_backend_rega */
    http_auth_backend_rega.p_d = p;
    http_auth_backend_set(&http_auth_backend_rega);

    return p;
}

static void mod_authn_rega_merge_config_cpv(plugin_config * const pconf, const config_plugin_value_t * const cpv) {
    switch (cpv->k_id) { /* index into static config_plugin_keys_t cpk[] */
      case 0: /* auth.backend.rega.port */
        pconf->auth_rega_port = (int)cpv->v.shrt;
        break;
      case 1: /* auth.rega.session-level */
        pconf->session_level = cpv->v.a;
        break;
      default:/* should not happen */
        return;
    }
}

static void mod_authn_rega_merge_config(plugin_config * const pconf, const config_plugin_value_t *cpv) {
    do {
        mod_authn_rega_merge_config_cpv(pconf, cpv);
    } while ((++cpv)->k_id != -1);
}

static void mod_authn_rega_patch_config(request_st * const r, plugin_data * const p) {
    p->conf = p->defaults; /* copy small struct instead of memcpy() */
    /*memcpy(&p->conf, &p->defaults, sizeof(plugin_config));*/
    for (int i = 1, used = p->nconfig; i < used; ++i) {
        if (config_check_cond(r, (uint32_t)p->cvlist[i].k_id))
            mod_authn_rega_merge_config(&p->conf,
                                        p->cvlist + p->cvlist[i].v.u2[0]);
    }
}

SETDEFAULTS_FUNC(mod_authn_rega_set_defaults) {
    static const config_plugin_keys_t cpk[] = {
      { CONST_STR_LEN("auth.backend.rega.port"),
        T_CONFIG_SHORT,
        T_CONFIG_SCOPE_CONNECTION }
     ,{ CONST_STR_LEN("auth.rega.session-level"),
        T_CONFIG_ARRAY_KVANY,
        T_CONFIG_SCOPE_CONNECTION }
     ,{ NULL, 0,
        T_CONFIG_UNSET,
        T_CONFIG_SCOPE_UNSET }
    };

    plugin_data * const p = p_d;
    if (!config_plugin_values_init(srv, p, cpk, "mod_authn_rega"))
        return HANDLER_ERROR;

    /* validate config directives
     * (init i to 0 if global context; to 1 to skip empty global context) */
    for (int i = !p->cvlist[0].v.u2[1]; i < p->nconfig; ++i) {
        const config_plugin_value_t *cpv = p->cvlist + p->cvlist[i].v.u2[0];
        for (; -1 != cpv->k_id; ++cpv) {
            if (1 != cpv->k_id) continue; /* auth.rega.session-level */
            for (uint32_t j = 0; j < cpv->v.a->used; ++j) {
                const data_unset * const du = cpv->v.a->data[j];
                const int32_t level = config_plugin_value_to_int32(du, -1);
                if (buffer_is_blank(&du->key) || du->key.ptr[0] != '/'
                    || level < 0 || level > 255) {
                    log_error(srv->errh, __FILE__, __LINE__,
                      "auth.rega.session-level needs a list of "
                      "\"/path-prefix\" => <level 0..255>");
                    return HANDLER_ERROR;
                }
            }
        }
    }

    /* initialize p->defaults from global config context */
    if (p->nconfig > 0 && p->cvlist->v.u2[1]) {
        const config_plugin_value_t *cpv = p->cvlist + p->cvlist->v.u2[0];
        if (-1 != cpv->k_id)
            mod_authn_rega_merge_config(&p->defaults, cpv);
    }

    return HANDLER_GO_ON;
}

static handler_t mod_authn_rega_basic(request_st * const r, void *p_d, const http_auth_require_t * const require, const buffer * const username, const char * const pw) {
    plugin_data *p = (plugin_data *)p_d;

    UNUSED(require);

    mod_authn_rega_patch_config(r, p);

    if(1 == mod_authn_rega_checkAuth(p->conf.auth_rega_port, username->ptr, pw, r->conf.errh)) {
      //auth ok
        return HANDLER_GO_ON;
    } else {
        return HANDLER_ERROR;
    }
}

/* The request is refused: it needs a session of a user of a higher level. */
static handler_t mod_authn_rega_session_reject(request_st * const r, const char * const why) {
    if (r->conf.log_request_handling) {
        log_debug(r->conf.errh, __FILE__, __LINE__,
          "url denied by auth.rega.session-level (%s): %s", why, r->uri.path.ptr);
    }

    r->http_status = 403; /* Forbidden */
    r->handler_module = NULL;
    return HANDLER_FINISHED;
}

/* request helpers: begin (tested by scripts/testcases/build/test_lighttpd_session_level.py) */
static int mod_authn_rega_hex(const char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

/* Decodes the name of a query parameter (%XX and +) into out (at most size-1
 * characters) and returns its length, or -1 if it is longer or malformed. */
static int mod_authn_rega_decode_name(const char *s, const size_t len, char * const out, const size_t size) {
    size_t n = 0;
    for (size_t i = 0; i < len; ++i) {
        char c = s[i];
        if (c == '%') {
            if (i + 2 >= len) return -1;
            const int hi = mod_authn_rega_hex(s[i+1]);
            const int lo = mod_authn_rega_hex(s[i+2]);
            if (hi < 0 || lo < 0) return -1;
            c = (char)((hi << 4) | lo);
            i += 2;
        }
        else if (c == '+') {
            c = ' ';
        }
        if (n + 1 >= size) return -1;
        out[n++] = c;
    }
    out[n] = '\0';
    return (int)n;
}

/* Takes the id of the session from the query string: exactly one parameter
 * "sid" with the value @<id>@ (as the WebUI passes it; the @ may be encoded),
 * the id of letters and digits. Writes the id without the @ to sid
 * (REGA_SESSION_ID_MAX+1 characters) and returns 1, otherwise 0. */
static int mod_authn_rega_query_sid(const buffer * const query, char * const sid) {
    const char *s = query->ptr;
    const char * const end = s ? s + buffer_clen(query) : NULL;
    int found = 0;

    while (s != NULL && s < end) {
        /* one parameter: up to the next separator */
        const char *e = s;
        while (e < end && *e != '&' && *e != ';') ++e;
        const char *eq = s;
        while (eq < e && *eq != '=') ++eq;

        /* the name, written in any way, decides whether it is the session */
        char name[8];
        const int nlen = mod_authn_rega_decode_name(s, (size_t)(eq - s), name, sizeof(name));
        if (nlen == 3 && name[0] == 's' && name[1] == 'i' && name[2] == 'd') {
            /* only once, and the name written plainly */
            if (found || (eq - s) != 3 || eq == e) return 0;
            found = 1;

            const char *v = eq + 1;
            if (v < e && *v == '@') ++v;
            else if (e - v >= 3 && v[0] == '%' && v[1] == '4' && v[2] == '0') v += 3;
            else return 0;

            size_t n = 0;
            while (v < e && ((*v >= '0' && *v <= '9') || (*v >= 'A' && *v <= 'Z') || (*v >= 'a' && *v <= 'z'))) {
                if (n >= REGA_SESSION_ID_MAX) return 0;
                sid[n++] = *v++;
            }
            sid[n] = '\0';
            if (n == 0) return 0;

            if (e - v == 1 && *v == '@') ++v;
            else if (e - v == 3 && v[0] == '%' && v[1] == '4' && v[2] == '0') v += 3;
            else return 0;
        }

        s = (e < end) ? e + 1 : e;
    }

    return found;
}

/* The path of a request that needs a session level is written plainly: the
 * backend behind it must see the same path as the prefix was matched with.
 * (letters, digits, '.', '_', '-' and single '/'; no segment starts with '.') */
static int mod_authn_rega_plain_path(const buffer * const target) {
    const char *s = target->ptr;
    const char * const end = s + buffer_clen(target);
    if (s == end || *s != '/') return 0;
    for (; s < end && *s != '?'; ++s) {
        const char c = *s;
        if (c == '/') {
            if (s + 1 < end && (s[1] == '/' || s[1] == '.')) return 0;
        }
        else if (!((c >= '0' && c <= '9') || (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z')
                   || c == '.' || c == '_' || c == '-')) {
            return 0;
        }
    }
    return 1;
}

/* request helpers: end */

/* auth.rega.session-level = ( "/path-prefix" => <level>, ... )
 *
 * A request whose path starts with one of the prefixes (the longest one
 * decides) needs the session of a user of at least that level, passed as the
 * query parameter sid=@<id>@: 1 guest, 2 user, 8 administrator, 0 for no
 * session at all. ReGaHss is asked for the level of the user of the session.
 * Everything that is not a clear yes refuses the request with 403. */
URIHANDLER_FUNC(mod_authn_rega_uri_handler) {
    plugin_data * const p = p_d;
    mod_authn_rega_patch_config(r, p);

    const array * const levels = p->conf.session_level;
    if (NULL == levels || 0 == levels->used) return HANDLER_GO_ON;

    const data_unset *match = NULL;
    uint32_t mlen = 0;
    const uint32_t plen = buffer_clen(&r->uri.path);
    for (uint32_t i = 0; i < levels->used; ++i) {
        const data_unset * const du = levels->data[i];
        const uint32_t klen = buffer_clen(&du->key);
        if (klen <= plen && (NULL == match || klen > mlen)
            && 0 == memcmp(r->uri.path.ptr, du->key.ptr, klen)) {
            match = du;
            mlen = klen;
        }
    }
    if (NULL == match) return HANDLER_GO_ON;

    const int32_t needed = config_plugin_value_to_int32(match, 255);
    if (needed <= 0) return HANDLER_GO_ON;

    if (!mod_authn_rega_plain_path(&r->target))
        return mod_authn_rega_session_reject(r, "path");

    char sid[REGA_SESSION_ID_MAX + 1];
    if (!mod_authn_rega_query_sid(&r->uri.query, sid))
        return mod_authn_rega_session_reject(r, "no session");

    const int port = p->conf.auth_rega_port ? p->conf.auth_rega_port : REGA_AUTH_PORT_DEFAULT;
    if (mod_authn_rega_sessionLevel(port, sid, r->conf.errh) < needed)
        return mod_authn_rega_session_reject(r, "level");

    return HANDLER_GO_ON;
}

/* Asks ReGaHss for the level of the user of a session ("sid=<id>", answered
 * with the level as a number). Returns 0 for no such session, for no answer
 * and for an answer that is no level. */
static int mod_authn_rega_sessionLevel(int port, const char* sid, log_error_st *errh) {
    char msg[4 + REGA_SESSION_ID_MAX + 1];
    const size_t len = strlen(sid);
    if (len == 0 || len > REGA_SESSION_ID_MAX) {
        return 0;
    }
    memcpy(msg, "sid=", 4);
    memcpy(msg + 4, sid, len);

    int answerLength = 16;
    char answer[16];
    memset(answer, 0, sizeof(answer));
    mod_authn_rega_sendMsg(msg, (int)(4 + len), port, answer, &answerLength, errh);
    if (answerLength < 1 || answerLength > 3) {
        return 0;
    }

    int level = 0;
    for (int i = 0; i < answerLength; ++i) {
        if (answer[i] < '0' || answer[i] > '9') {
            return 0;
        }
        level = level * 10 + (answer[i] - '0');
    }
    return level;
}

static int mod_authn_rega_checkAuth(int port, const char* user, const char* pass, log_error_st *errh) {

    //assemble message

    char msg[1024];
    memset(msg, 0, sizeof(char)*1024);

    const int lengthUser = strlen(user);
    const int lengthPass = strlen(pass);
    if((lengthUser + lengthPass + 1)  > 1023) {
        return 0;
    }

    int m = 0;
    //user
    for(int i = 0 ; i < lengthUser && m <= 1022; i++) {
        const char c = user[i];
        if(c == '\\') {
            msg[m] = '\\';
            m++;
            msg[m] = '\\';
        } else if(c == ':') {
            msg[m] = '\\';
            m++;
            msg[m] = ':';
        } else {
            msg[m] = c;
        }
        m++;
    }

    //delimiter
    msg[m] = ':';
    m++;
    //pass
    for(int i = 0; i < lengthPass && m <= 1022; i++) {
        const char c = pass[i];
        if(c == '\\') {
            msg[m] = '\\';
            m++;
            msg[m] = '\\';
        }
        else if(c == ':') {
            msg[m] = '\\';
            m++;
            msg[m] = ':';
        }
        else {
            msg[m] = c;
        }
        m++;
    }

    //Create socket and send
    int answerLength = 128;
    char answer[answerLength];
    memset(answer, 0, sizeof(char)*answerLength);
    mod_authn_rega_sendMsg(msg, m, port, answer, &answerLength, errh);
    if(strcmp("1", answer) == 0) {
      return 1;
    }

    return 0;
}

static void mod_authn_rega_sendMsg(const char* msg, const int msgLength, const int regaPort, char* answer, int* answerLength, log_error_st *errh) {
    const int answerBufferLength = *answerLength;
    *answerLength = 0;

    //create socket
    int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if(sock == -1) {
        return;
    }

    // define a timeout for recvfrom()/send() or otherwise these calls
    // can block
    struct timeval tv;
    tv.tv_sec = 1;
    tv.tv_usec = 0;
    if(setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv)) < 0 ||
       setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv)) < 0) {
        close(sock);
        return;
    }

    struct sockaddr_in addrRega, addrMe;

    memset(&addrRega, 0, sizeof(addrRega));
    addrRega.sin_family = AF_INET;
    addrRega.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addrRega.sin_port = htons(regaPort);
    memset(&addrMe, 0, sizeof(addrMe));
    addrMe.sin_family = AF_INET;
    addrMe.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    //addrMe.sin_port = htons(0);

    if(bind(sock, &addrMe, sizeof(addrMe)) == -1) {
        close(sock);
        return;
    }

    //send msg
    if(sendto(sock, msg, msgLength, 0, &addrRega, sizeof(addrRega)) == -1 ) {
        log_error(errh, __FILE__, __LINE__, "could not send auth request to rega");
        close(sock);
        return;
    }

    //receive answer
    memset(&addrRega, 0, sizeof(addrRega));
    socklen_t sLength = sizeof(addrRega);
    int result = -1;
    if((result = recvfrom(sock, answer, answerBufferLength, 0, &addrRega, &sLength)) == -1) {
        log_error(errh, __FILE__, __LINE__, "could not receive auth answer from rega");
        close(sock);
        return;
    }

    *answerLength = result;

    //check if the answer comes from correct port....
    if(sLength != 0) {
        int port = ntohs(addrRega.sin_port);

        if( ! (port == regaPort && addrRega.sin_addr.s_addr == htonl(INADDR_LOOPBACK))) {
          *answerLength = 0;
        }
    }

    close(sock);
}

int mod_authn_rega_plugin_init(plugin *p);
int mod_authn_rega_plugin_init(plugin *p) {
    p->version     = LIGHTTPD_VERSION_ID;
    p->name        = "authn_rega";
    p->init        = mod_authn_rega_init;
    p->set_defaults= mod_authn_rega_set_defaults;
    p->handle_uri_clean = mod_authn_rega_uri_handler;

    return 0;
}
