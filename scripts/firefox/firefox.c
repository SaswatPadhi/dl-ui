/* The rest of Firefox's ways, where curl_cffi's libcurl (its TLS, its HTTP/2 settings) stops short:
 * the order of its headers, each kind of request's weight, its first stream's number, and what it
 * says over HTTP/2 alone. Loaded before that library (LD_PRELOAD, for curl as for Python), these
 * functions stand in for libcurl's and its nghttp2's, and call them.
 *
 * Only requests that say they're Firefox's (their User-Agent) are changed.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <link.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

struct slist { char *data; struct slist *next; };
enum { /* curl/curl.h's, and curl-impersonate's */
	HTTP_VERSION = 84, URL = 10002, HTTPHEADER = 10023, ACCEPT_ENCODING = 10102,
	SSL_EC_CURVES = 10298, ECH = 10325, HTTPHEADER_ORDER = 11030,
	HTTP_2_OVER_TLS = 4
};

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
static const char SCRIPT[] = "Host,User-Agent,Accept,Accept-Language,Accept-Encoding,*,"
	"Sec-Fetch-Storage-Access,Referer,Range,Content-Type,Content-Length,Origin,Connection,Cookie,"
	"Sec-Fetch-Dest,Sec-Fetch-Mode,Sec-Fetch-Site,Priority";
static const char MEDIA[] = "Host,User-Agent,Accept,Accept-Language,Range,*,"
	"Sec-Fetch-Storage-Access,Connection,Referer,Cookie,"
	"Sec-Fetch-Dest,Sec-Fetch-Mode,Sec-Fetch-Site,Accept-Encoding,Priority";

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

static const char *value(const struct slist *headers, const char *name)
{
	for (size_t len = strlen(name); headers; headers = headers->next)
		if (!strncasecmp(headers->data, name, len) && headers->data[len] == ':')
			return headers->data + len + 1 + strspn(headers->data + len + 1, " ");
	return "";
}

/* The order of a request's headers: their kind's, any others in their place. */
static void write_order(char *order, size_t room, const struct slist *headers)
{
	const char *accept = value(headers, "Accept"), *kind = SCRIPT;
	if (!strncmp(accept, "video/", 6) || !strncmp(accept, "audio/", 6))
		kind = MEDIA;
	else if (!strncmp(accept, "text/html", 9) || !strncmp(accept, "image/", 6) || *value(headers, "X-Requested-With"))
		kind = PAGE;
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

/* The last request of this thread's whose headers are Firefox's, and their order. */
static _Thread_local struct { void *curl; char order[4096]; } last;

/* What goes with them: their order, HTTP/2 over TLS alone, and no key of the site's to say hello
 * with (ECH), as through a proxy: each connection would wait for what DNS says of one. */
static void set_ways(int (*setopt)(void *, int, ...), void *curl)
{
	setopt(curl, HTTPHEADER_ORDER, last.order);
	setopt(curl, HTTP_VERSION, HTTP_2_OVER_TLS);
	setopt(curl, ECH, "grease");
}

int curl_easy_setopt(void *curl, int option, ...)
{
	static int (*real)(void *, int, ...);
	va_list args;
	va_start(args, option);
	void *to = va_arg(args, void *);
	va_end(args);
	REAL("curl_easy_setopt");
	if (option == URL)
		packed = is_packed(to);
	else if (option == ACCEPT_ENCODING && packed)
		to = NULL;
	else if (option == HTTPHEADER) {
		last.curl = strstr(value(to, "User-Agent"), "Firefox/") ? curl : NULL;
		if (last.curl) {
			write_order(last.order, sizeof last.order, to);
			set_ways(real, curl);
			join_priority(to);
		}
	}
	return real(curl, option, to);
}

/* Python's come before it says whom to pose as, which has an order of its own. */
int curl_easy_impersonate(void *curl, const char *target, int default_headers)
{
	static int (*real)(void *, const char *, int);
	REAL("curl_easy_impersonate");
	int result = real(curl, target, default_headers);
	if (last.curl == curl)
		set_ways((int (*)(void *, int, ...))curl_easy_setopt, curl);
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
