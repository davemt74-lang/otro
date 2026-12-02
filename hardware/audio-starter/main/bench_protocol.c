#include "bench_protocol.h"

#include <limits.h>
#include <math.h>
#include <string.h>
#include "cJSON.h"

static bool fail(bench_request_t *r, const char *code, const char *message)
{
    r->error_code = code;
    r->error_message = message;
    return false;
}

static bool token(const char *value, size_t max)
{
    if (!value || !value[0] || strlen(value) > max) return false;
    for (const char *p = value; *p; ++p) {
        if (!((*p >= 'a' && *p <= 'z') || (*p >= 'A' && *p <= 'Z') ||
              (*p >= '0' && *p <= '9') || *p == '-' || *p == '_')) return false;
    }
    return true;
}

static bool hex_id(const char *value)
{
    if (!value || strlen(value) != 32) return false;
    for (unsigned i = 0; i < 32; ++i) {
        if (!((value[i] >= '0' && value[i] <= '9') ||
              (value[i] >= 'a' && value[i] <= 'f'))) return false;
    }
    return true;
}

static bool flat_ascii(const char *s, size_t length)
{
    bool quoted = false;
    bool escaped = false;
    unsigned depth = 0;
    for (size_t i = 0; i < length; ++i) {
        unsigned char ch = (unsigned char)s[i];
        if (ch < 32 || ch > 126) return false;
        if (quoted) {
            if (escaped) {
                /* Reject Unicode escapes, including decoded embedded NUL. */
                if (ch == 'u') return false;
                escaped = false;
            } else if (ch == '\\') escaped = true;
            else if (ch == '"') quoted = false;
        } else if (ch == '"') quoted = true;
        else if (ch == '{') { if (++depth != 1) return false; }
        else if (ch == '}') { if (depth-- != 1) return false; }
        else if (ch == '[' || ch == ']') return false;
    }
    return !quoted && !escaped && depth == 0;
}

bool bench_command_mutates(bench_command_t command)
{
    return command >= BENCH_CMD_RECORD && command <= BENCH_CMD_CLEAR;
}

static bench_command_t command_from_name(const char *name)
{
    static const char *names[] = {"", "hello", "status", "record", "stop", "play", "tone", "cancel", "clear"};
    for (unsigned i = 1; i < sizeof(names) / sizeof(names[0]); ++i) {
        if (strcmp(name, names[i]) == 0) return (bench_command_t)i;
    }
    return BENCH_CMD_INVALID;
}

static bool integer_between(const cJSON *item, uint32_t low, uint32_t high)
{
    return cJSON_IsNumber(item) && isfinite(item->valuedouble) &&
           item->valuedouble >= low && item->valuedouble <= high &&
           floor(item->valuedouble) == item->valuedouble;
}

bool bench_parse_request(const char *line, size_t length, bench_request_t *r)
{
    memset(r, 0, sizeof(*r));
    if (!line || length == 0 || length > BENCH_LINE_MAX || !flat_ascii(line, length))
        return fail(r, "INVALID_JSON", "Expected a flat printable ASCII JSON object within 1024 bytes");
    const char *end = NULL;
    cJSON *root = cJSON_ParseWithLengthOpts(line, length + 1, &end, true);
    if (!root || !cJSON_IsObject(root) || end != line + length) {
        cJSON_Delete(root);
        return fail(r, "INVALID_JSON", "Expected one complete JSON object");
    }
    const cJSON *id = cJSON_GetObjectItemCaseSensitive(root, "id");
    const cJSON *command = cJSON_GetObjectItemCaseSensitive(root, "command");
    if (cJSON_IsString(id) && token(id->valuestring, BENCH_ID_MAX)) strcpy(r->id, id->valuestring);
    if (cJSON_IsString(command) && token(command->valuestring, sizeof(r->command_name) - 1))
        strcpy(r->command_name, command->valuestring);
    r->command = command_from_name(r->command_name);

    bool valid = true;
    const cJSON *entry = NULL;
    cJSON_ArrayForEach(entry, root) {
        for (const cJSON *prior = root->child; prior != entry; prior = prior->next) {
            if (strcmp(prior->string, entry->string) == 0) {
                valid = fail(r, "DUPLICATE_FIELD", "Duplicate JSON fields are not accepted");
                break;
            }
        }
        if (!valid) break;
        bool allowed = strcmp(entry->string, "protocol") == 0 || strcmp(entry->string, "id") == 0 ||
                       strcmp(entry->string, "command") == 0 ||
                       (r->command != BENCH_CMD_HELLO && strcmp(entry->string, "boot_id") == 0) ||
                       (bench_command_mutates(r->command) && strcmp(entry->string, "command_sequence") == 0) ||
                       (r->command == BENCH_CMD_RECORD && strcmp(entry->string, "duration_ms") == 0);
        if (!allowed) { valid = fail(r, "UNKNOWN_FIELD", "The request contains an unsupported field"); break; }
    }
    const cJSON *protocol = cJSON_GetObjectItemCaseSensitive(root, "protocol");
    if (valid && (!cJSON_IsString(protocol) || strcmp(protocol->valuestring, BENCH_PROTOCOL) != 0))
        valid = fail(r, "PROTOCOL_MISMATCH", "Expected vp3.audio-bench.v1");
    if (valid && !r->id[0]) valid = fail(r, "INVALID_ID", "Request id must contain 1 to 64 letters digits hyphens or underscores");
    if (valid && r->command == BENCH_CMD_INVALID) valid = fail(r, "INVALID_COMMAND", "Unsupported command");
    if (valid && r->command != BENCH_CMD_HELLO) {
        const cJSON *boot = cJSON_GetObjectItemCaseSensitive(root, "boot_id");
        if (!cJSON_IsString(boot) || !hex_id(boot->valuestring))
            valid = fail(r, "INVALID_BOOT_ID", "boot_id must be the 32 lowercase hex characters returned by hello");
        else strcpy(r->boot_id, boot->valuestring);
    }
    if (valid && bench_command_mutates(r->command)) {
        const cJSON *sequence = cJSON_GetObjectItemCaseSensitive(root, "command_sequence");
        if (!integer_between(sequence, 1, INT32_MAX))
            valid = fail(r, "INVALID_SEQUENCE", "command_sequence must be an integer from 1 through 2147483647");
        else r->sequence = (uint32_t)sequence->valuedouble;
    }
    if (valid && r->command == BENCH_CMD_RECORD) {
        const cJSON *duration = cJSON_GetObjectItemCaseSensitive(root, "duration_ms");
        if (!integer_between(duration, 100, BENCH_RECORD_MAX_MS))
            valid = fail(r, "INVALID_DURATION", "duration_ms must be an integer from 100 through 5000");
        else r->duration_ms = (uint32_t)duration->valuedouble;
    }
    cJSON_Delete(root);
    return valid;
}

bool bench_fence_request(bench_request_t *r, const char *boot_id, uint32_t *last_sequence)
{
    if (r->command != BENCH_CMD_HELLO && strcmp(r->boot_id, boot_id) != 0)
        return fail(r, "STALE_BOOT", "The device restarted; send hello and review the new session");
    if (bench_command_mutates(r->command)) {
        if (*last_sequence >= INT32_MAX || r->sequence != *last_sequence + 1)
            return fail(r, "SEQUENCE_MISMATCH", "Read status and use its next command sequence; never replay a mutation");
        *last_sequence = r->sequence;
    }
    return true;
}
