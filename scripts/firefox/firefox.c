/* The rest of Firefox's ways, where curl_cffi's libcurl (its TLS, its HTTP/2 settings) stops short:
 * the order of its headers, what they say where a site sends a request on, each kind of request's
 * weight, its first stream's number, and what it says over HTTP/2 alone. Loaded before that library
 * (LD_PRELOAD, for curl as for Python), these functions stand in for libcurl's and its nghttp2's,
 * and call them.
 *
 * Only requests that say they're Firefox's (their User-Agent) are changed; or all of them, where the
 * environment says which Firefox a tool is (tools()).
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <link.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

struct slist { char *data; struct slist *next; };
enum { /* curl/curl.h's, and curl-impersonate's */
	HTTP_VERSION = 84, URL = 10002, HTTPHEADER = 10023, ACCEPT_ENCODING = 10102,
	SSL_EC_CURVES = 10298, PREREQDATA = 10313, ECH = 10325, HTTPHEADER_ORDER = 11030,
	PREREQFUNCTION = 20312, HTTP_2_OVER_TLS = 4,
	EFFECTIVE_URL = 0x100001, EFFECTIVE_METHOD = 0x10003a, RESPONSE_CODE = 0x200002,
	REDIRECT_COUNT = 0x200014 /* (these four: curl_easy_getinfo's) */
};
struct header { char *name, *value; size_t amount, index; unsigned int origin; void *anchor; };

static int is_curl_cffi(struct dl_phdr_info *loaded, size_t size, void *path)
{
	(void)size;
	if (!loaded->dlpi_name || !strstr(loaded->dlpi_name, "/curl_cffi/"))
		return 0;
	*(const char **)path = loaded->dlpi_name;
	return 1;
}

/* The function that one here stands in for: the next of its name (curl's libcurl), or else
 * curl_cffi's, which Python loads for itself alone. */
static void *next(const char *name)
{
	const char *path = NULL;
	void *function = dlsym(RTLD_NEXT, name), *library;
	if (!function && dl_iterate_phdr(is_curl_cffi, &path) && (library = dlopen(path, RTLD_LAZY | RTLD_NOLOAD)))
		function = dlsym(library, name);
	return function;
}

#define REAL(name) if (!real) real = (__typeof__(real))next(name)

/* Firefox's headers in its order, by the kind of request; "*": any others. */
static const char PAGE[] = "Host,User-Agent,Accept,Accept-Language,Accept-Encoding,*,"
	"Sec-Fetch-Storage-Access,Connection,Referer,Range,Content-Type,Content-Length,Origin,Cookie,"
	"Upgrade-Insecure-Requests,Sec-Fetch-Dest,Sec-Fetch-Mode,Sec-Fetch-Site,Sec-Fetch-User,Priority";
static const char FORM[] = "Host,User-Agent,Accept,Accept-Language,Accept-Encoding,*,"
	"Content-Type,Content-Length,Origin,Connection,Referer,Cookie,"
	"Upgrade-Insecure-Requests,Sec-Fetch-Dest,Sec-Fetch-Mode,Sec-Fetch-Site,Sec-Fetch-User,Priority";
static const char SCRIPT[] = "Host,User-Agent,Accept,Accept-Language,Accept-Encoding,*,"
	"Sec-Fetch-Storage-Access,Referer,Range,Content-Type,Content-Length,Origin,Connection,Cookie,"
	"Sec-Fetch-Dest,Sec-Fetch-Mode,Sec-Fetch-Site,Priority";
static const char MEDIA[] = "Host,User-Agent,Accept,Accept-Language,Range,*,"
	"Sec-Fetch-Storage-Access,Connection,Referer,Cookie,"
	"Sec-Fetch-Dest,Sec-Fetch-Mode,Sec-Fetch-Site,Accept-Encoding,Priority";

/* Each kind of request, by what it takes (its Accept): what it's for, and how it's asked for. */
static const struct kind { const char *takes, *dest, *mode, *order; } KINDS[] = {
	{ "text/html", "document", "navigate", PAGE }, { "image/", "image", "no-cors", PAGE },
	{ "video/", "video", "no-cors", MEDIA }, { "audio/", "audio", "no-cors", MEDIA },
	{ "", "empty", "cors", SCRIPT }
};

/* What a tool says of itself (and "Sec-..."), which is Firefox's to say. */
static const char OF_ITSELF[] = "User-Agent,Upgrade-Insecure-Requests,Priority,Connection,TE,DNT";

/* Files that are compressed themselves: a server that says so of one (Content-Encoding: gzip, for
 * a .tar.gz) doesn't mean it's to be undone. */
static const char PACKED[] = " gz tgz z bz2 tbz2 xz txz zst br svgz zip 7z rar ";

static _Thread_local int packed; /* whether the last URL set is such a file's */

static int is_packed(const char *url)
{
	size_t end = url ? strcspn(url, "?#") : 0, start = end;
	char ext[8] = " ";
	while (start && url[start - 1] != '.' && url[start - 1] != '/')
		start--;
	if (!start || url[start - 1] == '/' || end == start || end - start > 4)
		return 0;
	strncat(ext, url + start, end - start);
	return strcasestr(PACKED, strcat(ext, " ")) != NULL;
}

/* Where a header is in an order (its name up to ":" or ";"); -1: it isn't. */
static int place(const char *order, const char *header)
{
	size_t len = strcspn(header, ":;");
	for (int n = 0; order; n++, order = strchr(order, ',') ? strchr(order, ',') + 1 : NULL)
		if (!strncasecmp(order, header, len) && (order[len] == ',' || !order[len]))
			return n;
	return -1;
}

/* What a header says ("": nothing, and it isn't sent). */
static const char *says(const char *header)
{
	header += strcspn(header, ":");
	return header + strspn(header, ": ");
}

static const char *value(const struct slist *headers, const char *name)
{
	for (size_t len = strlen(name); headers; headers = headers->next)
		if (!strncasecmp(headers->data, name, len) && headers->data[len] == ':')
			return says(headers->data);
	return "";
}

/* The Firefox that a tool asks as (yt-dlp, say), by its User-Agent (CURL_FIREFOX_AGENT); its TLS is
 * CURL_FIREFOX_TARGET's, with CURL_FIREFOX_CURVES. Only what's of the request itself is the tool's to
 * say then (its cookies, its page, what it takes): the rest is what Firefox says with one like it. */
static const char *tools(void)
{
	return getenv("CURL_FIREFOX_AGENT");
}

/* Whether a tool's request is one that only a page's script makes: it sends what's no form's, or has a
 * header that no link opened has (X-Requested-With, say; an Origin, which a form has too). */
static int is_scripts(const struct slist *headers)
{
	const char *sends = value(headers, "Content-Type");
	for (const struct slist *h = headers; h; h = h->next)
		if (*says(h->data) && place(PAGE, h->data) < 0 && place(OF_ITSELF, h->data) < 0
		    && strncasecmp(h->data, "Sec-", 4))
			return 1;
	return *sends ? !strstr(sends, "form") : *value(headers, "Origin") != 0;
}

static const struct kind *kind_of(const struct slist *headers)
{
	const char *takes = value(headers, "Accept");
	const struct kind *kind = KINDS;
	if (!*takes && tools())
		takes = is_scripts(headers) ? "*/*" : "text/html";
	while (strncmp(takes, kind->takes, strlen(kind->takes)))
		kind++;
	return kind;
}

/* The order of a request's headers: their kind's (it sends something: a form's), any others in their
 * place. */
static void write_order(char *order, size_t room, const struct slist *headers, int sends)
{
	const char *kind = *value(headers, "X-Requested-With") ? PAGE : kind_of(headers)->order;
	kind = kind == PAGE && sends ? FORM : kind;
	size_t len = strchr(kind, '*') - kind;
	memcpy(order, kind, len);
	for (const struct slist *h = headers; h; h = h->next) {
		size_t name = strcspn(h->data, ":;");
		if (place(kind, h->data) < 0 && len + name + sizeof PAGE < room) {
			memcpy(order + len, h->data, name);
			order[len + name] = ',';
			len += name + 1;
		}
	}
	strcpy(order + len, strchr(kind, '*') + 2);
}

/* Firefox sends its Priority over HTTP/1.1 too, which libcurl leaves out: at the end of the header
 * listed before it, it's sent (over HTTP/2, whose headers libcurl reads from that text, as one of
 * its own). */
static void join_priority(struct slist *headers)
{
	for (struct slist *before = headers; before && before->next; before = before->next) {
		struct slist *priority = before->next;
		if (strncasecmp(priority->data, "Priority:", 9))
			continue;
		char *both = malloc(strlen(before->data) + strlen(priority->data) + 3);
		if (!both)
			return;
		strcat(strcat(strcpy(both, before->data), "\r\n"), priority->data);
		free(before->data);
		before->data = both;
		before->next = priority->next;
		free(priority->data);
		free(priority);
		return;
	}
}

/* How long the start of a link is that says where it is ("https://a.example.com:8443"). */
static int origin(const char *link)
{
	const char *host = strstr(link, "://");
	return host ? host + 3 - link + strcspn(host + 3, "/?#") : 0;
}

/* Its site, near enough: the last two names of its host ("example.com"). How long they are. */
static int site(const char *link, const char **names)
{
	const char *host = strstr(link, "://") + 3, *end = host + strcspn(host, ":/?#");
	int dots = 0;
	for (*names = end; *names > host && ((*names)[-1] != '.' || ++dots < 2);)
		--*names;
	return end - *names;
}

enum { SAME_ORIGIN, SAME_SITE, CROSS_SITE };
static const char *const AWAY[] = { "same-origin", "same-site", "cross-site" };

/* How far a link is from the page that asks for it. */
static int away(const char *page, const char *link)
{
	const char *here, *there;
	int len = origin(page), scheme = strcspn(page, ":") + 1;
	if (!len || !origin(link))
		return CROSS_SITE;
	if (len == origin(link) && !strncasecmp(page, link, len))
		return SAME_ORIGIN;
	len = site(page, &here);
	return len == site(link, &there) && !strncasecmp(here, there, len) && !strncasecmp(page, link, scheme)
		? SAME_SITE : CROSS_SITE;
}

/* A transfer whose headers are Firefox's: as it was given them, and as they are where it's asked for
 * now; its page; and how far from that it is, or was on the way there. */
struct transfer {
	void *curl;
	const struct slist *given;
	struct slist *now;
	const char *page;
	int away;
	struct transfer *next;
};

static struct transfer *transfer(void *curl)
{
	static _Thread_local struct transfer *all;
	struct transfer *one = all;
	while (one && one->curl != curl)
		one = one->next;
	if (!one && (one = calloc(1, sizeof *one))) {
		one->curl = curl;
		one->next = all;
		all = one;
	}
	return one;
}

/* libcurl's */
static int (*setopt)(void *, int, ...), (*getinfo)(void *, int, ...);
static struct slist *(*append)(struct slist *, const char *);
static void (*free_all)(struct slist *);

/* What stands in for libcurl's calls it: found once. */
static void find_real(void)
{
	if (setopt)
		return;
	getinfo = (__typeof__(getinfo))next("curl_easy_getinfo");
	append = (__typeof__(append))next("curl_slist_append");
	free_all = (__typeof__(free_all))next("curl_slist_free_all");
	setopt = (__typeof__(setopt))next("curl_easy_setopt");
}

/* A tool asks how a site answered: one that turned it down is told of here, with the address, as few
 * tools say which it was. ("a check": it looks at who's there first, by its own word.) */
int curl_easy_getinfo(void *curl, int what, ...)
{
	static int (*get)(void *, const char *, size_t, unsigned int, int, struct header **);
	struct header *said;
	const char *link = "";
	va_list args;
	va_start(args, what);
	void *to = va_arg(args, void *);
	va_end(args);
	find_real();
	int result = getinfo(curl, what, to);
	if (result || what != RESPONSE_CODE || !tools())
		return result;
	long status = *(long *)to;
	if (!get)
		get = (__typeof__(get))next("curl_easy_header");
	int check = get && !get(curl, "cf-mitigated", 0, 1, -1, &said) && !strcasecmp(said->value, "challenge");
	check |= get && !get(curl, "x-amzn-waf-action", 0, 1, -1, &said);
	check |= status == 403 && get && !get(curl, "server", 0, 1, -1, &said) && strcasestr(said->value, "ddos-guard");
	if ((check || status == 403 || status == 429 || status == 503) && !getinfo(curl, EFFECTIVE_URL, &link))
		fprintf(stderr, "[dl-ui] turned down (%ld%s): %s\n", status, check ? ", a check" : "", link);
	return result;
}

/* The page that a request comes from ("": none; it's a link opened): its Referer. A tool may leave
 * it out of what only a page asks for (its script, or a form): by its Origin then, or else its tool's
 * link's (CURL_FIREFOX_PAGE). */
static const char *page_of(const struct slist *headers, int only_a_pages)
{
	const char *page = value(headers, "Referer"), *tools_link = getenv("CURL_FIREFOX_PAGE");
	if (!*page && only_a_pages && !*(page = value(headers, "Origin")) && tools_link)
		page = tools_link;
	return page;
}

/* Before a request goes: the first says what it was given. Where a site sends it on, it says what
 * Firefox does there: how far that is from its page, of which another site isn't told more than its
 * own; and what's for https alone, or none of it (that it's from a page of https, too). Its Origin
 * goes with whatever sends something, and with what a script asks of another host: with no other. */
static int before(void *of, char *to, char *from, int port, int own_port)
{
	struct transfer *t = of;
	const struct kind *kind = kind_of(t->given);
	const char *link = "", *method = "GET", *agent = tools();
	char header[1024], order[4096];
	long sent_on = 0;
	(void)to, (void)from, (void)port, (void)own_port;
	getinfo(t->curl, EFFECTIVE_URL, &link);
	getinfo(t->curl, EFFECTIVE_METHOD, &method);
	getinfo(t->curl, REDIRECT_COUNT, &sent_on);
	int script = kind->order == SCRIPT, sends = strcmp(method, "GET") && strcmp(method, "HEAD");
	if (!sent_on)
		t->page = page_of(t->given, agent && (script || sends));
	const char *page = t->page;
	int secure = !strncasecmp(link, "https:", 6), far = away(page, link);
	int anew = sent_on || agent;
	int opened = agent && kind == KINDS && !*value(t->given, "Range"); /* (a page) */
	t->away = sent_on && t->away > far ? t->away : far;
	int has_origin = sends || (script && t->away);
	free_all(t->now);
	t->now = NULL;
#define SAY(...) (snprintf(header, sizeof header, __VA_ARGS__), t->now = append(t->now, header))
	for (const struct slist *h = t->given; h; h = h->next) {
		if (anew && !strncasecmp(h->data, opened ? "Accept-Encoding:" : "Accept-Encoding: g", opened ? 16 : 18))
			SAY("Accept-Encoding: gzip, deflate%s", secure ? ", br, zstd" : "");
		else if (anew && far && !strncasecmp(h->data, "Referer:", 8)) {
			if (secure || strncasecmp(page, "https:", 6))
				SAY("Referer: %.*s/", origin(page), page);
		} else if (agent && !has_origin && !strncasecmp(h->data, "Origin:", 7))
			continue;
		else if (!anew || (agent ? strncasecmp(h->data, "Sec-", 4) && place(OF_ITSELF, h->data) < 0
					   : strncasecmp(h->data, "Sec-Fetch-", 10)))
			t->now = append(t->now, h->data);
	}
	if (anew && *page && !*value(t->given, "Origin")) {
		if (has_origin)
			SAY("Origin: %.*s", origin(page), page);
		if (!*value(t->given, "Referer") && (secure || strncasecmp(page, "https:", 6)))
			SAY("Referer: %.*s/", origin(page), page);
	}
	if (agent) {
		SAY("User-Agent: %s", agent);
		if (!*value(t->given, "Accept"))
			SAY("Accept: %s", script ? "*/*" : "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8");
		if (!*value(t->given, "Accept-Language"))
			SAY("Accept-Language: en-US,en;q=0.9");
		SAY("Connection: keep-alive");
		if (!script)
			SAY("Upgrade-Insecure-Requests: 1");
	}
	if (anew && secure) {
		SAY("Sec-Fetch-Dest: %s", kind->dest);
		SAY("Sec-Fetch-Mode: %s", kind->mode);
		SAY("Sec-Fetch-Site: %s", *page || kind != KINDS ? AWAY[t->away] : "none");
		if (kind == KINDS)
			SAY("Sec-Fetch-User: ?1");
		if (far == CROSS_SITE && (*kind->dest == 'i' || *kind->dest == 'v'))
			SAY("Sec-Fetch-Storage-Access: none");
	}
	if (agent && !script)
		SAY("Priority: u=0, i"); /* (last: join_priority) */
	join_priority(t->now);
	write_order(order, sizeof order, t->given, sends);
	setopt(t->curl, HTTPHEADER, t->now);
	setopt(t->curl, HTTPHEADER_ORDER, order);
	return 0;
}

/* The last request of this thread's whose headers are Firefox's. */
static _Thread_local void *last;

/* What goes with them: HTTP/2 over TLS alone, and no key of the site's to say hello with (ECH), as
 * through a proxy: each connection would wait for what DNS says of one. */
static void set_ways(void *curl)
{
	setopt(curl, HTTP_VERSION, HTTP_2_OVER_TLS);
	setopt(curl, ECH, "grease");
}

int curl_easy_setopt(void *curl, int option, ...)
{
	va_list args;
	va_start(args, option);
	void *to = va_arg(args, void *);
	va_end(args);
	find_real();
	if (option == URL)
		packed = is_packed(to);
	else if (option == ACCEPT_ENCODING && packed)
		to = NULL;
	else if (option == ACCEPT_ENCODING && tools() && to && !strncmp(to, "gzip", 4))
		to = "gzip, deflate, br, zstd"; /* (curl_cffi's own leave one out) */
	else if (option == HTTPHEADER) {
		struct transfer *t = tools() || strstr(value(to, "User-Agent"), "Firefox/") ? transfer(curl) : NULL;
		last = t ? curl : NULL;
		if (t) {
			t->given = to;
			set_ways(curl);
			setopt(curl, PREREQDATA, t);
		}
		setopt(curl, PREREQFUNCTION, t ? before : NULL);
	}
	return setopt(curl, option, to);
}

/* Python's come before it says whom to pose as, which has an order of its own. */
int curl_easy_impersonate(void *curl, const char *target, int default_headers)
{
	static int (*real)(void *, const char *, int);
	REAL("curl_easy_impersonate");
	const char *its = getenv("CURL_FIREFOX_TARGET"), *curves = getenv("CURL_FIREFOX_CURVES");
	int result = real(curl, tools() && its ? its : target, default_headers && !tools());
	if (last == curl) {
		set_ways(curl);
		if (curves)
			setopt(curl, SSL_EC_CURVES, curves);
	}
	return result;
}

/* For curl, which has no option for them (nor for the rest of its TLS: CURL_IMPERSONATE, which the
 * library goes by itself). */
void *curl_easy_init(void)
{
	static void *(*real)(void);
	const char *curves = getenv("CURL_FIREFOX_CURVES");
	REAL("curl_easy_init");
	void *curl = real();
	if (curl && curves)
		curl_easy_setopt(curl, SSL_EC_CURVES, curves);
	return curl;
}

struct nv { uint8_t *name, *value; size_t namelen, valuelen; uint8_t flags; };
struct priority { int32_t stream, weight; uint8_t exclusive; };

static const struct nv *field(const struct nv *nva, size_t n, const char *name)
{
	for (; n; n--, nva++)
		if (nva->namelen == strlen(name) && !memcmp(nva->name, name, nva->namelen))
			return nva;
	return NULL;
}

static int starts(const struct nv *field, const char *with)
{
	return field && field->valuelen >= strlen(with) && !memcmp(field->value, with, strlen(with));
}

/* A request over HTTP/2: the first is Firefox's stream 3, each has its kind's weight. */
int32_t nghttp2_submit_request(void *session, const void *pri, const struct nv *nva, size_t n,
			       const void *body, void *data)
{
	static int32_t (*real)(void *, const void *, const struct nv *, size_t, const void *, void *);
	static uint32_t (*get)(void *);
	static int (*set)(void *, int32_t);
	const struct nv *agent = field(nva, n, "user-agent"), *accept = field(nva, n, "accept");
	REAL("nghttp2_submit_request");
	if (!agent || !memmem(agent->value, agent->valuelen, "Firefox/", 8))
		return real(session, pri, nva, n, body, data);
	if (!get)
		get = (__typeof__(get))next("nghttp2_session_get_next_stream_id");
	if (!set)
		set = (__typeof__(set))next("nghttp2_session_set_next_stream_id");
	if (get(session) == 1)
		set(session, 3);
	struct priority weight = { 0, starts(accept, "text/html") ? 42 : starts(accept, "image/") ? 14 : 22, 0 };
	struct nv all[n + 1];
	memcpy(all, nva, n * sizeof *nva);
	if (!field(nva, n, "te"))
		all[n++] = (struct nv){ (uint8_t *)"te", (uint8_t *)"trailers", 2, 8, 0 };
	return real(session, &weight, all, n, body, data);
}

/* It says goodbye with no word of why (libcurl's: "shutdown"). */
int nghttp2_submit_goaway(void *session, uint8_t flags, int32_t last, uint32_t error,
			  const uint8_t *why, size_t len)
{
	static int (*real)(void *, uint8_t, int32_t, uint32_t, const uint8_t *, size_t);
	(void)why, (void)len;
	REAL("nghttp2_submit_goaway");
	return real(session, flags, last, error, NULL, 0);
}
