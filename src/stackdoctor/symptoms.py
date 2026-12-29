"""Common errors in the logs of common programs (part of `stackdoctor why`).

A log is untrusted text. These patterns only read it: nothing in it is ever run, and
a line is shown only after `errorlog.clean_text`.

A symptom has a weight: 3 says exactly what is wrong, 2 often does, and 1 is any other
error. A line can also say that things work again (`says_it_works`), and a server also
logs the mistakes of its clients (`client_mistake`).
"""

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from stackdoctor.errorlog import ERROR_WORD, NOT_USEFUL

Kind = Literal[
    "name_not_found",
    "connection_refused",
    "cannot_connect",
    "timeout",
    "login_failed",
    "missing_database",
    "missing_variable",
    "missing_file",
    "permission_denied",
    "port_in_use",
    "out_of_memory",
    "other_version",
    "bad_setting",
    "other",
]

TITLES: dict[Kind, str] = {
    "name_not_found": "host name not found",
    "connection_refused": "connection refused",
    "cannot_connect": "could not connect",
    "timeout": "no answer in time",
    "login_failed": "login failed",
    "missing_database": "missing database or table",
    "missing_variable": "missing variable or setting",
    "missing_file": "missing file or program",
    "permission_denied": "permission denied",
    "port_in_use": "port already in use",
    "out_of_memory": "out of memory",
    "other_version": "its data is from another version",
    "bad_setting": "a setting was not accepted",
    "other": "error",
}
# Errors about reaching something else, so the cause can be over there.
CONNECTION_KINDS = frozenset({"name_not_found", "connection_refused", "cannot_connect", "timeout"})


# What an error says is near its start. The rest would only cost time.
_READ = 1500
# A log repeats its lines, and an error is compared with the lines after it. So what a line
# says is worked out once. More lines than one log has, to be sure.
_REMEMBERED = 4096


@dataclass(frozen=True)
class Program:
    """A common server: its image, how logs call it, and its usual ports."""

    image: re.Pattern[str]
    words: re.Pattern[str]
    ports: frozenset[int]


def _program(image: str, words: str, *ports: int) -> Program:
    name = re.compile(rf"(?:^|[/\-_])(?:{image})(?:$|[:@\-_])", re.IGNORECASE)
    return Program(name, re.compile(words, re.IGNORECASE), frozenset(ports))


PROGRAMS: dict[str, Program] = {
    "postgres": _program(
        r"postgres|postgresql|postgis|timescaledb|pgvector|timescaledb-ha",
        r"postgres|psycopg|\bpg_|\bpsql\b|\bpgx\b|\bpq:",
        5432,
    ),
    "mysql": _program(r"mysql|mariadb|percona|mysql-server", r"mysql|mariadb|\bSQLSTATE\b", 3306),
    "mongo": _program(r"mongo|mongodb|mongodb-community-server", r"mongo", 27017),
    "redis": _program(r"redis|valkey|redis-stack|redis-stack-server|keydb", r"redis|valkey", 6379),
    "rabbitmq": _program(r"rabbitmq", r"rabbit|\bamqp|\bpika\b", 5672, 15672),
    "kafka": _program(r"kafka|cp-kafka|redpanda", r"kafka|\bbroker", 9092, 29092, 9093),
    "zookeeper": _program(r"zookeeper|cp-zookeeper", r"zookeeper", 2181),
    "elasticsearch": _program(
        r"elasticsearch|opensearch", r"elastic|opensearch|\bes_|:9200\b", 9200, 9300
    ),
    "sqlserver": _program(r"mssql|server(?=:20\d\d)|azure-sql-edge", r"sql server|mssql", 1433),
    "memcached": _program(r"memcached", r"memcache", 11211),
    "minio": _program(r"minio", r"minio|\bs3\b", 9000),
    "nats": _program(r"nats", r"\bnats\b", 4222),
}


def program_of(image: str | None) -> str | None:
    """The common server that an image runs, by its name."""
    # A tool for a database has another name before or after it: `mongo-express`.
    if not image or re.search(r"exporter|express|admin|commander|insight|-ui\b|gui", image):
        return None
    return next((name for name, p in PROGRAMS.items() if p.image.search(image)), None)


@lru_cache(_REMEMBERED)
def programs_named(text: str) -> frozenset[str]:
    text = text[:_READ]
    return frozenset(name for name, p in PROGRAMS.items() if p.words.search(text))


def _any(*patterns: str) -> re.Pattern[str]:
    return re.compile("|".join(patterns), re.IGNORECASE)


# The first that fits counts, so what is more exact comes first.
_SYMPTOMS: tuple[tuple[Kind, int, re.Pattern[str]], ...] = (
    (
        "name_not_found",
        3,
        _any(
            r"\bENOTFOUND\b",
            r"\bEAI_(?:AGAIN|NONAME)\b",
            r"could not translate host ?name",
            r"name or service not known",
            r"temporary failure in name resolution",
            r"name does not resolve",
            r"nodename nor servname",
            r"no address associated with (?:host)?name",
            r"\bno such host(?: is known)?\b",
            r"host not found in upstream",
            r"\bUnknownHostException\b",
            r"unknown (?:mysql |mariadb )?(?:server )?host\b",
            r"could ?n[o']t resolve (?:host|server|proxy|the host)",
            r"no resolvable bootstrap",
            r"getaddrinfo(?: for \S+)? failed",
            r"failed to (?:resolve|lookup address|look up address)",
            r"\bNXDOMAIN\b",
            r"host is unknown|unknown host|host not found\b|\bbad address '",
        ),
    ),
    (
        "out_of_memory",
        3,
        _any(
            r"heap out of memory",
            r"\bOutOfMemoryError\b",
            r"java heap space",
            r"\bout of memory\b",
            r"cannot allocate memory",
            r"\bbad_alloc\b",
            r"\bOOMKilled\b",
            r"insufficient memory for the java runtime",
            r"allowed memory size of \d+ bytes exhausted",
        ),
    ),
    (
        "port_in_use",
        3,
        _any(
            r"\bEADDRINUSE\b",
            r"address (?:is )?already in use",
            r"port is already allocated",
            r"port \d+ (?:is |was )?already (?:in use|used|allocated)",
            r"only one usage of each socket address",
        ),
    ),
    (
        "login_failed",
        3,
        _any(
            r"password authentication failed",
            r"access denied for user",
            r"\bER_ACCESS_DENIED",
            r"login failed for user",
            r"\bWRONGPASS\b",
            r"\bAuthenticat(?:ion|e)\w*(?:Error|Exception|Failed)\b",
            r"\bNOAUTH\b",
            r"\bNOPERM\b",
            r"\bACCESS_REFUSED\b",
            r"(?:PLAIN|AMQPLAIN) login refused",
            r"no pg_hba\.conf entry",
            r"invalid username-password pair",
            r"no password (?:was )?(?:supplied|provided)|empty password returned by client",
            r"client password must be a string",
            r"client sent AUTH, but no password is set|without any password configured",
            r"sasl (?:authentication|login) failed|\bSaslAuthenticationException\b",
            r"bad auth\b|auth(?:entication)? (?:has )?failed|failed to authenticate",
            r"unable to authenticate|authentication (?:is )?required|requires authentication",
            r"missing authentication credentials",
            r"not authorized (?:on|for|to)\b",
            r"(?:invalid|incorrect) (?:credentials|login|username or password|password|api key)"
            r".{0,60}\b(?:database|broker|server|smtp|ldap|amqp|redis|mongo|sql)",
            r"\brole [\"'\[]\S+ does not exist",
            r"\b535[ \-]5?\.?\d?.{0,20}auth",
        ),
    ),
    (
        "missing_database",
        3,
        _any(
            r"database [\"'`\[]?[^\s\"'`]+[\"'`\]]? (?:does not|doesn't) exist",
            r"unknown database",
            r"\bER_BAD_DB_ERROR\b",
            r"cannot open database",
            r"database .{1,60} not found",
            r"relation [\"'\[]\S+ does not exist",
            r"\bno such table\b",
            r"table [\"'`]\S+ doesn'?t exist",
            r"table [\"'`]\S+ does not exist in the current database",
            r"base table or view not found|\bER_NO_SUCH_TABLE\b|\bUndefinedTable\b",
            r"\bindex_not_found_exception\b",
        ),
    ),
    (
        "missing_variable",
        3,
        _any(
            r"\bKeyError:? '[A-Z][A-Z0-9_]+'",
            r"\b(?:environment|env)(?:[ .\-]?(?:variables?|vars?))\b.{0,80}"
            r"(?:not (?:been )?(?:set|defined|found|provided|specified)|(?:is |are )?missing"
            r"|(?:is |are )?required|undefined|must be|empty)",
            r"(?:missing|required|undefined|unset|expected|set the|no value for)"
            r"(?: required)?(?: the)? (?:environment|env)\b",
            r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b[\"'`]? (?:(?:environment|env) ?(?:variable|var) )?"
            r"(?:is |was |are |has )?"
            r"(?:not (?:been )?(?:set|defined|found|provided|specified|configured)|missing"
            r"|required|undefined|empty|must (?:be|not be)|unbound|cannot be empty)",
            r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]+: (?:parameter not set|unbound variable|field required)",
            r"\bunbound variable\b|\bparameter not set\b|parameter null or not set",
            r"(?:missing|must (?:set|specify|provide|define)|need to (?:set|specify|provide)"
            r"|please (?:set|specify|provide|define))\b.{0,40}\b[A-Z][A-Z0-9]*_[A-Z0-9_]+",
            r"is not specified|you need to specify one (?:or more )?of",
            r"superuser password is not specified",
            r"could not resolve placeholder",
            r"\bsecretOrPrivateKey must have a value",
            r"\bthe SECRET_KEY setting must not be empty",
        ),
    ),
    (
        "missing_file",
        3,
        _any(
            r"cannot find (?:module|package)|\bMODULE_NOT_FOUND\b|\bModuleNotFoundError\b",
            r"\bno module named\b",
            r"\bClassNotFoundException\b|could not find or load main class",
            r"unable to access jarfile",
            r"executable file not found",
            r"\bexec format error\b",
            r"exec[^\n]{0,80}: no such file or directory",
            r"can't open file '",
            r"could not open (?:configuration |config |input )?file",
            r"missing script:",
            r"\bcould not find driver\b|\bclass \"[\w\\]+\" not found",
            r"are you trying to mount a directory onto a file",
        ),
    ),
    (
        "connection_refused",
        3,
        _any(
            r"\bECONNREFUSED\b",
            r"connection (?:was )?refused",
            r"actively refused",
            r"can't connect to (?:local |remote )?(?:mysql|mariadb|server).{0,80}\(\d*11[15]",
            r"connect\(\) failed \(111",
            r"connection to \S+ refused",
        ),
    ),
    (
        "other_version",
        3,
        _any(
            r"database files are incompatible with server",
            r"unsupported (?:redo|undo) log format",
        ),
    ),
    (
        "bad_setting",
        3,
        _any(
            r"unknown (?:directive|option|variable|argument|configuration|command|setting)",
            r"unrecognized (?:configuration parameter|option|arguments?|setting)",
            r"invalid (?:configuration|config|value for|option|directive|port|url|uri|dsn"
            r"|connection string|number of arguments|mount config)",
            r"directive is not allowed here|directive is duplicate",
            r"bad directive|\bFATAL CONFIG FILE ERROR\b",
            r"(?:config(?:uration)?|yaml|json|toml|ini|settings?)(?: file)? (?:parse|parsing|syntax"
            r"|validation)? ?(?:error|is invalid)",
            r"\b(?:yaml|toml|json)\b.{0,40}(?:unmarshal|parse|parsing|scanner|decode)",
            r"unsupported file format",
            r"data directory .{0,120}(?:has wrong ownership|has invalid permissions"
            r"|exists but is not empty)",
            r"in 18\+, these docker images are configured to store database data",
            r"has no installed version|invalid argument",
        ),
    ),
    (
        "timeout",
        2,
        _any(
            r"\bETIMEDOUT\b|\bESOCKETTIMEDOUT\b|\bEHOSTUNREACH\b|\bENETUNREACH\b",
            r"(?:connection|connect|operation|request|read|upstream|dial|handshake)"
            r"(?: \w{1,20})? timed? ?out",
            r"\bi/o timeout\b",
            r"timeout (?:expired|exceeded|of \d+\s?ms|while|after|was reached)",
            r"\bConnectTimeout|\bReadTimeout|\bTimeoutException\b|\bTimeoutError\b",
            r"deadline exceeded",
            r"no route to host|network is unreachable",
        ),
    ),
    (
        "permission_denied",
        2,
        _any(
            r"\bEACCES\b|\bEPERM\b",
            r"permission denied",
            r"operation not permitted",
            r"\bAccessDeniedException\b|\bUnauthorizedAccessException\b",
            r"\bread-only file system\b|\bEROFS\b",
            r"(?:is )?not writ(?:e)?able",
        ),
    ),
    (
        "missing_file",
        2,
        _any(
            r"\bENOENT\b",
            r"no such file or directory",
            r"\bFileNotFound(?:Error|Exception)\b",
            r"\bNoSuchFileException\b",
            r"(?:command|file|directory|template|config(?:uration)?(?: file)?) (?:was |is )?"
            r"(?:not found|does not exist|missing)",
            r"^\S{1,80}: (?:line \d+: |\d+: )?\S{1,80}: not found$",
            r"^(?:/bin/)?(?:ba)?sh: .{1,120}: not found$",
        ),
    ),
    (
        "cannot_connect",
        2,
        _any(
            r"communications link failure",
            r"\bNoBrokersAvailable\b",
            r"\bMongo(?:Server)?SelectionError\b|\bServerSelectionTimeoutError\b"
            r"|\bMongoNetworkError\b|\bMongooseServerSelectionError\b|server selection error",
            r"(?:could ?n[o']t|can ?n[o']t|can't|unable to|failed to|error) "
            r"(?:connect(?:ing)?|open(?:ing)? (?:a )?connection|establish)\b",
            r"connection (?:error|failed|failure|closed unexpectedly|terminated|reset)\b",
            r"can ?no?t reach database|can't reach database",
            r"connection to node -?\d+ .{0,80}could not be established",
            r"\bconnect\w*exception\b",
            r"\bis the (?:server|docker daemon) running\b",
            r"no live upstreams",
        ),
    ),
)

# An error a program itself calls one. Lower case `error` alone is often only a word.
_MARKED = re.compile(
    r"(?:^|[\s\[(\"'=:|<])(?:ERROR|FATAL|CRITICAL|PANIC|SEVERE|EMERG|CRIT|ERR)\b"
    r"|\[(?:error|emerg|crit|alert|fatal)\]"
    r"|\b(?:level|severity|lvl)[\"']?\s*[=:]\s*[\"']?(?:error|fatal|critical|panic|[56]0\b)"
    r"|\b[A-Za-z]*[a-z](?:Error|Exception)\b"
    r"|\bError:|^\s*(?:[Ee]rror|[Ff]atal|[Pp]anic)\b"
    r"|\bTraceback \(most|\b[Uu]ncaught\b|\b[Uu]nhandled\b"
)
# JSON logs of Node.js programs: 50 is an error, 60 is fatal.
_LEVEL_NUMBER = re.compile(r"\blevel\"\s*:\s*[56]0\b")
_QUIET = re.compile(
    r"\blevel[\"']?\s*[=:]\s*[\"']?(?:info|debug|trace)\b|(?-i:\b(?:DEBUG|TRACE)\b)"
    r"|\b(?:0|no) (?:errors?|failed|failures?)\b|\berrors?[=:]\s*(?:0|null|none|nil|false)\b",
    re.IGNORECASE,
)
_INFO = re.compile(r"(?:^|[\s\[(|])INFO(?:RMATION)?\b|\[(?:info|notice|note)\]")
_WARNING = re.compile(
    r"(?:^|[\s\[(|])(?:WARN(?:ING)?|warn(?:ing)?|(?<!PHP )Warning)\b[\]:)|\s]|\[warn(?:ing)?\]"
    r"|\blevel[\"']?\s*[=:]\s*[\"']?(?:warn(?:ing)?\b|40\b)"
)
# About something that the program can do without, or a visitor's own mistake.
_OPTIONAL = re.compile(
    r"\bdisabl(?:ed|ing)\b|falling back|\bfallback\b|\boptional\b"
    r"|\bskipp(?:ed|ing)\b|\bignor(?:ed|ing)\b"
    r"|\b(?:update|version)s? check|check(?:ing)? for updates|\btelemetry\b|\banalytics\b|\bgeoip"
    r"|\busing (?:the )?default|/(?:favicon|robots|apple-touch-icon|sitemap)[\w.\-]*"
    r"|HttpRequestMethodNotSupported|NoResourceFoundException|\bRoutingError\b"
    r"|NotFoundHttpException"
    r"|\bJsonWebTokenError\b|\bTokenExpiredError\b|\bError: aborted\b|CSRF|user with \w+ exists"
    r"|\b(?:GET|HEAD|POST|PUT|PATCH|DELETE) /\S{0,200} .{0,40}\b40[1345]\b",
    re.IGNORECASE,
)
_FRAME = re.compile(
    r"^\s+at |^\s*File \"|^\s*\.{3} \d+ more|^\s*from \S+:\d+:in |^\s*#\d+ |^\s+\^"
    r"|^\s+raise |^goroutine \d"
)
# On every start of a healthy official image, or about nothing that a user can set.
_HARMLESS = re.compile(
    r"mbind: operation not permitted|incomplete startup packet|vm\.overcommit_memory"
    r"|can not modify /etc/nginx|is not a file or does not exist"
    r"|\bnode_modules/.{0,80}\bwarn|npm (?:warn|notice)|\bDeprecat"
    r"|failed to read plugin provisioning files|\bxdg-open\b|\bNEXT_(?:REDIRECT|NOT_FOUND)\b"
    r"|io_uring|\bkernel does not support\b|unable to find any (?:custom|user)"
    r"|(?:pam_ambient|ld-musl).{0,80}no such file",
    re.IGNORECASE,
)

_STRONG_SUCCESS = re.compile(
    r"(?<!not )(?<!not yet )(?<!be )(?<!client )(?<!browser )(?<!socket )(?<!user )(?<!peer )"
    r"\b(?:re)?connected\b(?!:)"
    r"(?! (?:clients?|slaves?|replicas?|to .{1,60}(?:failed|refused)))"
    r"|connection (?:to .{1,60} )?(?:has been |was |is )?"
    r"(?:established|successful|succeeded|ok\b|restored|ready|opened|open\b)"
    r"|connect(?:ed|ion)? success|successful(?:ly)? (?:re)?connect|successfully (?:initiali[sz]ed"
    r"|started|migrated|authenticated|logged in)"
    r"|\bStarted \S+ in [\d.]+ ?s|ready (?:to accept|for) connections?|ready for start up"
    r"|migrat\w+ (?:are |is |were )?(?:complete|applied|done|finished|successful|up.to.date)"
    r"|no migrations to (?:apply|run)|\bcreated (?:the )?database\b"
    r"|\bdatabase \S{1,60} (?:was |has been |is )?(?:successfully )?created\b"
    r"|\b(?:database|db|postgres\w*|mysql|mariadb|mongo\w*|redis|kafka|rabbitmq|broker|server)"
    r"\S{0,30} "
    r"(?:is |are )?(?:now )?(?:ready|up\b|available|reachable)",
    re.IGNORECASE,
)
_WEAK_SUCCESS = re.compile(
    r"\blistening\b|\brunning (?:on|at)\b|\bserving (?:on|at)\b|\bserver (?:has )?"
    r"(?:started|running)"
    r"|\bstart(?:ed|up) (?:complete|server)|application startup complete|\bready in\b"
    r"|\bnow (?:ready|online)\b|booting worker|ready to handle connections|start worker processes",
    re.IGNORECASE,
)
_NOT_YET = re.compile(
    r"\b(?:fail|failed|failure|error|unable|cannot|can't|could not|not ready|waiting|will retry"
    r"|retrying|unavailable|until|refused|when|if)\b",
    re.IGNORECASE,
)
_RETRY = re.compile(
    r"\bretry|\bretries\b|\breconnect|\battempt|\btry(?:ing)? again|\bwaiting (?:for|on)\b"
    r"|\bsleeping\b|will try|not ready|unavailable",
    re.IGNORECASE,
)
_DATA_READY = re.compile(
    r"migrat|\bschema\b|\bseed|\btables? (?:was |were )?created"
    r"|\bcreated (?:the )?(?:table|database)"
    r"|initiali[sz]ed",
    re.IGNORECASE,
)
_GAVE_UP = re.compile(
    r"giving up|gave up|(?:max(?:imum)?|too many) (?:number of )?(?:retries|attempts|retry)"
    r"|retries (?:exceeded|exhausted)|no more (?:retries|attempts)|\baborting\b",
    re.IGNORECASE,
)
_NO_DATABASE = re.compile(
    r"database [\"'`\[]?[^\s\"'`]+[\"'`\]]? (?:does not|doesn't) exist|unknown database"
    r"|\bER_BAD_DB_ERROR\b|cannot open database \"",
    re.IGNORECASE,
)
_SETUP_FILE = re.compile(r"/docker-entrypoint-(?:initdb|startdb)\.d/")
_SETUP_STEP = re.compile(rf"\b(?:running|sourcing|executing) {_SETUP_FILE.pattern}")
# Docker makes an empty folder for a mounted file that does not exist.
_NO_SETUP_FILE = re.compile(
    rf"{_SETUP_FILE.pattern}[^:]+: (?:error: .{{1,60}}: )?Is a directory"
    # MySQL and MariaDB do not name the file.
    r"|^ERROR: Can't (?:initialize batch_readline|read from a directory 'stdin')"
)
_SETUP_DONE = re.compile(r"\binit process (?:complete|done)\b")
# The server's own JSON lines, what it says about a client (a health check, or itself when
# it stops), and what a script may repeat without harm.
_NOT_FROM_SCRIPT = re.compile(
    r"^\{\"t\":|^(?!psql).*\bFATAL:\s|already exists|\bignoring /", re.IGNORECASE
)
_CLIENT_MISTAKES: dict[str, re.Pattern[str]] = {
    "postgres": re.compile(r"\b(?:FATAL|ERROR):\s"),
    "mysql": re.compile(r"access denied for user|unknown database|aborted connection", re.I),
    "mongo": re.compile(r"authentication failed|usernotfound|not authorized", re.I),
    "rabbitmq": re.compile(
        r"login refused|access_refused|invalid credentials|closing amqp connection|not_allowed",
        re.I,
    ),
    "sqlserver": re.compile(r"login failed for user|error: 18456", re.I),
    "elasticsearch": re.compile(r"authentication (?:of|failed|failure)|unauthorized", re.I),
}
_SERVERS_OWN = re.compile(
    r"\bPANIC:|data directory|database files|lock file|configuration file|could not (?:open|access"
    r"|create|write|bind|load|map)|unrecognized configuration|no space left",
    re.IGNORECASE,
)

_NAME = r"(?<![\w.\-])[A-Za-z0-9_](?:[\w.\-]{0,250}[A-Za-z0-9_])?(?![\w\-])"
# Where a message names the host it means. With a port if there is one.
_HOSTS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        rf"\bupstream: \"\w+://(?P<host>{_NAME})(?::(?P<port>\d+))?",
        rf"\bhost not found in upstream \"(?P<host>{_NAME})(?::(?P<port>\d+))?",
        rf"\b(?:ENOTFOUND|EAI_AGAIN|EAI_NONAME) (?P<host>{_NAME})(?::(?P<port>\d+))?",
        rf"\bECONNREFUSED (?P<host>{_NAME}|::1):(?P<port>\d+)",
        rf"\bhost ?name \\?[\"'](?P<host>{_NAME})\\?[\"']",
        rf"\bserver at \\?\"(?P<host>{_NAME}|::1)\\?\"(?: \([^)]*\))?,? port (?P<port>\d+)",
        rf"\blookup (?P<host>{_NAME})(?: on \S+)?: ",
        rf"\bUnknownHostException: (?P<host>{_NAME})(?!\.\w*Exception)",
        rf"\bgetaddrinfo for (?P<host>{_NAME}) failed",
        rf"\bresolve(?: host| server| address)?:? \\?[\"']?(?P<host>{_NAME})(?::(?P<port>\d+))?",
        rf"\bserver (?:host )?(?:on )?'(?P<host>{_NAME})(?::(?P<port>\d+))?'",
        rf"\bunknown (?:mysql |mariadb )?(?:server )?host:? '?(?P<host>{_NAME})",
        rf"\bbad address '(?P<host>{_NAME})",
        rf"\bconnect(?:ing|ion)? to (?:server |host |node -?\d+ \()?\\?[\"'`]?(?:\w+://)?(?:[^\s/@]*@)?"
        rf"(?P<host>{_NAME}|::1)(?:/[\d.]+)?:(?P<port>\d+)",
        rf"host='(?P<host>{_NAME})', port=(?P<port>\d+)",
        r"\bdial (?:tcp|udp) (?P<host>[\d.]+|\[::1\]):(?P<port>\d+): ",
    )
)
_ADDRESS = re.compile(
    rf"(?<![\w.:/\-])(?P<host>{_NAME}|\[::1\])(?:/[\d.]+)?:(?P<port>\d{{2,5}})(?!\d|:\d)"
)
# Where a server says that it listens. The first address after the word counts.
_LISTENS = re.compile(
    r"\b(?:listen(?:s|ing)?|running|serving|started)\b[^:]{0,40}?\b(?:on|at)\b"
    r"|\bserver at\b|^\W*(?:Local|Network):",
    re.IGNORECASE,
)
_LISTEN_ADDRESS = re.compile(
    r"(?<![\w.])(?P<host>localhost|\d+(?:\.\d+){3}|\[[0-9a-f:]+\]|::1?|\*)"
    r"(?::|\", port )(?P<port>\d{2,5})(?!\d)",
    re.IGNORECASE,
)
_ONLY_ITSELF = re.compile(r"localhost|127(?:\.\d+){3}|::1", re.IGNORECASE)
# Docker's own DNS server, which is only asked.
_DNS_SERVER = "127.0.0.11"


@dataclass(frozen=True)
class Symptom:
    """What one line of a log says went wrong."""

    kind: Kind
    weight: int
    marked: bool  # the program itself calls it an error
    minor: bool  # only a warning, or about something optional
    pattern: re.Pattern[str]


@lru_cache(_REMEMBERED)
def recognize(line: str) -> Symptom | None:
    """The error in a line, or None. ``line`` has no terminal codes and no secrets."""
    return _find_symptom(line[:_READ])


def _find_symptom(line: str) -> Symptom | None:
    if _FRAME.search(line) or _HARMLESS.search(line) or _QUIET.search(line):
        return None
    marked = bool(_MARKED.search(line))
    if not marked and _INFO.search(line):
        return None
    minor = bool(_WARNING.search(line) or _OPTIONAL.search(line))
    for kind, weight, pattern in _SYMPTOMS:
        if pattern.search(line):
            return Symptom(kind, weight, marked, minor, pattern)
    named = ERROR_WORD.search(line) or _LEVEL_NUMBER.search(line)
    if marked and named and not NOT_USEFUL.search(line):
        return Symptom("other", 1, True, minor, named.re)
    return None


@lru_cache(_REMEMBERED)
def hosts_named(line: str) -> tuple[tuple[str, int | None], ...]:
    """The hosts that an error is about, in the clearest form first."""
    return tuple(_find_hosts(line[:_READ]))


def _find_hosts(line: str) -> list[tuple[str, int | None]]:
    found: list[tuple[str, int | None]] = []
    for pattern in _HOSTS:
        match = pattern.search(line)
        if match and match["host"] != _DNS_SERVER:
            port = match.groupdict().get("port")
            found.append((match["host"].strip("[]").lower(), int(port) if port else None))
            if match["host"][0].isalpha() or "upstream" in pattern.pattern:
                return found
    for match in _ADDRESS.finditer(line):
        host = match["host"].strip("[]").lower()
        if host != _DNS_SERVER and int(match["port"]) < 65536:
            found.append((host, int(match["port"])))
    return found


@lru_cache(_REMEMBERED)
def listens_on(line: str) -> tuple[int, bool] | None:
    """The port that a server says it listens on, and whether only its own container can
    reach it there."""
    line = line[:_READ]
    said = _LISTENS.search(line)
    if said is None or _NOT_YET.search(line) or _MARKED.search(line):
        return None
    address = _LISTEN_ADDRESS.search(line, said.end())
    if address is None:
        return None
    host = address["host"].strip("[]")
    return int(address["port"]), bool(_ONLY_ITSELF.fullmatch(host))


def client_mistake(program: str | None, line: str) -> bool:
    """Whether a running server only logs what one of its clients did wrong."""
    pattern = _CLIENT_MISTAKES.get(program or "")
    return bool(pattern and pattern.search(line) and not _SERVERS_OWN.search(line))


def is_per_request(line: str) -> bool:
    """Whether it is a proxy's error about one request, so the next can work."""
    return "upstream" in line and "client:" in line


@lru_cache(_REMEMBERED)
def request_path(line: str) -> str | None:
    """The path of the request that a proxy's or web server's line is about."""
    line = line[:_READ]
    match = re.search(r"\"(?:GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS) ([^\s?\"]{1,500})", line)
    return match[1] if match else None


def answers_well(line: str, path: str | None) -> bool:
    """Whether a proxy or web server says that a request for the same path worked."""
    return (
        path is not None and request_path(line) == path and bool(re.search(r"\" [23]\d\d ", line))
    )


def says_data_is_ready(line: str) -> bool:
    """Whether a success is about tables or databases, not only about a connection."""
    return bool(_DATA_READY.search(line))


@lru_cache(_REMEMBERED)
def says_it_works(line: str) -> Literal["surely", "maybe"] | None:
    """Whether a line says that a connection or the whole program works."""
    line = line[:_READ]
    if _NOT_YET.search(line) or _MARKED.search(line):
        return None
    if _STRONG_SUCCESS.search(line):
        return "surely"
    return "maybe" if _WEAK_SUCCESS.search(line) else None


def says_it_retries(line: str) -> bool:
    return bool(_RETRY.search(line)) and not _GAVE_UP.search(line)


@lru_cache(_REMEMBERED)
def says_it_gave_up(line: str) -> bool:
    return bool(_GAVE_UP.search(line[:_READ]))


def names_a_database(line: str) -> bool:
    """Whether a whole database is missing, and not a table in it."""
    return bool(_NO_DATABASE.search(line[:_READ]))


def runs_setup_script(line: str) -> bool:
    """Whether an official image says which script it runs on its first start."""
    return bool(_SETUP_STEP.search(line))


def says_setup_is_done(line: str) -> bool:
    """Whether an official image says that its setup came to its end."""
    return bool(_SETUP_DONE.search(line))


def says_script_is_missing(line: str) -> bool:
    """Whether a server found an empty folder in place of a setup script."""
    return bool(_NO_SETUP_FILE.search(line))


def setup_error(line: str, *, in_setup: bool) -> Symptom | None:
    """What went wrong in a script that a server runs on its first start, or None."""
    if not in_setup and not _SETUP_FILE.search(line):
        return None
    if says_script_is_missing(line):
        return Symptom("missing_file", 3, marked=True, minor=False, pattern=_NO_SETUP_FILE)
    symptom = recognize(line)
    if symptom is None or symptom.minor or _NOT_FROM_SCRIPT.search(line):
        return None
    return symptom if symptom.weight > 1 or symptom.marked else None
