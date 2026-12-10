// 4.2.0.13：本地文字结果和 TextMessageHandler 写入服务器编号的持久化调用点。
static constexpr uintptr_t text_task_rva = 0x5725070;
static constexpr uintptr_t text_local_copy_rva = 0x793a10;
static constexpr uintptr_t text_local_copy_caller = 0x5725227;
static constexpr uintptr_t text_local_identity_rva = 0x2396250;
static constexpr uintptr_t text_local_identity_sync_caller = 0x1843ed9;
static constexpr uintptr_t text_server_update_rva = 0x3a7a430;
static constexpr uintptr_t text_server_update_caller = 0x3b271bf;
static constexpr uintptr_t text_server_update_alternate_caller = 0x3b2fc0a;
static constexpr uintptr_t text_message_session_rva = 0xaaa810;

using TextTask = void (__fastcall*)(const unsigned char*);
using TextLocalResult = void* (__fastcall*)(void*, const unsigned char*);
using TextServerUpdate = uintptr_t (__fastcall*)(void*, SharedMessage*, uint32_t, uint8_t);

static TextTask original_text_task = nullptr;
static TextLocalResult original_text_local_copy = nullptr;
static TextLocalResult original_text_local_identity = nullptr;
static TextServerUpdate original_text_server_update = nullptr;
static void* volatile text_server_owner = nullptr;
static DWORD text_server_tls = TLS_OUT_OF_INDEXES;
static bool text_server_hooks_attempted = false, text_server_hooks_ready = false;

struct TextServerReport {
    wchar_t path[MAX_PATH];
    uint32_t local_id;
    uint64_t server_id;
    uint64_t observed_at_unix_ms;
};

struct PendingTextServerId {
    TextServerReport report;
    uint64_t expires;
    char session[128];
    char uuid[128];
    bool submitted;
};

static SRWLOCK text_server_lock = SRWLOCK_INIT;
static PendingTextServerId pending_text_server_ids[128]{};
static constexpr uint64_t text_server_retention_ms = 120000;

static bool is_text_server_group(const char* target) {
    constexpr char suffix[] = "@chatroom";
    const size_t length = std::strlen(target);
    return length >= sizeof(suffix) - 1 && !std::strcmp(target + length - (sizeof(suffix) - 1), suffix);
}

static const char* text_server_string(const SmallString* value) {
    return value->capacity >= 16 ? *reinterpret_cast<const char* const*>(value->data) : value->data;
}

static bool text_server_matches(const SmallString* value, const char* expected) {
    const size_t length = std::strlen(expected);
    return value->length == length && std::memcmp(text_server_string(value), expected, length) == 0;
}

static TextCompletion* active_text_server_completion() {
    auto owner = static_cast<TextCompletion*>(TlsGetValue(text_server_tls));
    return owner == InterlockedCompareExchangePointer(&text_server_owner, nullptr, nullptr) ? owner : nullptr;
}

static bool format_text_server_report_path(wchar_t (&path)[MAX_PATH], const wchar_t* submission_path) {
    return _snwprintf_s(path, MAX_PATH, _TRUNCATE, L"%ls.server.json", submission_path) >= 0;
}

static void write_text_server_report(const TextServerReport& report) {
    if (!report.server_id) return;
    FILE* log = nullptr;
    if (_wfopen_s(&log, report.path, L"wb") != 0 || !log) return;
    std::fprintf(log, "{\"local_id\":%u,\"server_id\":\"%llu\",\"observed_at_unix_ms\":%llu}\n",
                 report.local_id, static_cast<unsigned long long>(report.server_id),
                 static_cast<unsigned long long>(report.observed_at_unix_ms));
    std::fclose(log);
}

static void capture_local_text_result(TextCompletion* completion, const unsigned char* native_result) {
    const auto session = reinterpret_cast<const SmallString*>(native_result);
    if (!text_server_matches(session, completion->config.target)) return;
    const auto local_id = *reinterpret_cast<const uint32_t*>(native_result + 0x24);
    if (!local_id) return;
    completion->local_id = local_id;
    const auto uuid = reinterpret_cast<const SmallString*>(native_result + 0x30);
    if (!uuid->length || uuid->length >= sizeof(PendingTextServerId::uuid)) return;

    wchar_t report_path[MAX_PATH]{};
    if (!format_text_server_report_path(report_path, completion->config.base.log_path)) return;
    const auto now = GetTickCount64();
    AcquireSRWLockExclusive(&text_server_lock);
    PendingTextServerId* available = nullptr;
    for (auto& pending : pending_text_server_ids) {
        if (pending.expires && !std::wcscmp(pending.report.path, report_path)) {
            if (pending.report.local_id == local_id && text_server_matches(uuid, pending.uuid)) {
                ReleaseSRWLockExclusive(&text_server_lock);
                return;
            }
            available = &pending;
            break;
        }
        if (!available || pending.expires < available->expires) available = &pending;
    }
    *available = {};
    available->expires = now + text_server_retention_ms;
    available->report.local_id = local_id;
    wcscpy_s(available->report.path, report_path);
    strcpy_s(available->session, completion->config.target);
    std::memcpy(available->uuid, text_server_string(uuid), static_cast<size_t>(uuid->length));
    ReleaseSRWLockExclusive(&text_server_lock);
}

static void finish_text_server_submission(TextCompletion* completion, bool success) {
    if (!completion->local_id) return;
    wchar_t path[MAX_PATH]{};
    if (!format_text_server_report_path(path, completion->config.base.log_path)) return;
    TextServerReport report{};
    AcquireSRWLockExclusive(&text_server_lock);
    for (auto& pending : pending_text_server_ids) {
        if (!pending.expires || std::wcscmp(pending.report.path, path)) continue;
        if (!success || pending.report.local_id != completion->local_id) {
            pending.expires = 0;
        } else if (pending.report.server_id) {
            report = pending.report;
            pending.expires = 0;
        } else {
            pending.submitted = true;
        }
        break;
    }
    ReleaseSRWLockExclusive(&text_server_lock);
    write_text_server_report(report);
}

static void __fastcall track_text_task(const unsigned char* task) {
    _InterlockedIncrement(&active_callbacks);
    const auto holder = *reinterpret_cast<const unsigned char* const*>(task + 8);
    void* current = holder ? *reinterpret_cast<void* const*>(holder + 8) : nullptr;
    void* previous = TlsGetValue(text_server_tls);
    if (current != InterlockedCompareExchangePointer(&text_server_owner, nullptr, nullptr)) current = nullptr;
    const BOOL scoped = TlsSetValue(text_server_tls, current);
    __try {
        original_text_task(task);
    } __finally {
        if (scoped) TlsSetValue(text_server_tls, previous);
        _InterlockedDecrement(&active_callbacks);
    }
}

static void* __fastcall track_text_local_identity(void* output, const unsigned char* record) {
    _InterlockedIncrement(&active_callbacks);
    const auto caller = reinterpret_cast<uintptr_t>(_ReturnAddress()) - core_base;
    void* result = nullptr;
    __try {
        result = original_text_local_identity(output, record);
        if (caller == text_local_identity_sync_caller) {
            if (auto completion = active_text_server_completion()) {
                // 在同一发送上下文中登记本地消息，随后微信才派发网络任务。
                const auto body = reinterpret_cast<const SmallString*>(record + 0x180);
                if (text_server_matches(body, completion->config.base.text))
                    capture_local_text_result(completion, static_cast<const unsigned char*>(output));
            }
        }
    } __finally {
        _InterlockedDecrement(&active_callbacks);
    }
    return result;
}

static void* __fastcall track_text_local_result(void* output, const unsigned char* source) {
    _InterlockedIncrement(&active_callbacks);
    const auto caller = reinterpret_cast<uintptr_t>(_ReturnAddress()) - core_base;
    void* result = nullptr;
    __try {
        if (caller == text_local_copy_caller) {
            if (auto completion = active_text_server_completion()) capture_local_text_result(completion, source);
        }
        result = original_text_local_copy(output, source);
    } __finally {
        _InterlockedDecrement(&active_callbacks);
    }
    return result;
}

static void capture_text_server_update(const unsigned char* record) {
    if (*reinterpret_cast<const uint32_t*>(record + 0x168) != 2) return;
    uint32_t local_id;
    uint64_t server_id;
    std::memcpy(&local_id, record + 0x144, sizeof(local_id));
    std::memcpy(&server_id, record + 0x148, sizeof(server_id));
    if (!local_id || !server_id) return;

    const auto uuid = reinterpret_cast<const SmallString*>(record + 0x2c8);
    using Session = const SmallString* (__fastcall*)(const unsigned char*);
    TextServerReport report{};
    const auto now = GetTickCount64();
    AcquireSRWLockExclusive(&text_server_lock);
    for (auto& pending : pending_text_server_ids) {
        if (pending.expires <= now || pending.report.local_id != local_id ||
            pending.report.server_id || !text_server_matches(uuid, pending.uuid)) continue;
        const auto session = reinterpret_cast<Session>(core_base + text_message_session_rva)(record);
        if (!text_server_matches(session, pending.session)) continue;
        FILETIME time{};
        GetSystemTimePreciseAsFileTime(&time);
        const uint64_t ticks = static_cast<uint64_t>(time.dwHighDateTime) << 32 | time.dwLowDateTime;
        pending.report.server_id = server_id;
        pending.report.observed_at_unix_ms = (ticks - 116444736000000000ull) / 10000;
        if (pending.submitted) {
            report = pending.report;
            pending.expires = 0;
        }
        break;
    }
    ReleaseSRWLockExclusive(&text_server_lock);
    write_text_server_report(report);
}

static uintptr_t __fastcall track_text_server_update(void* context, SharedMessage* stored, uint32_t mode, uint8_t flag) {
    _InterlockedIncrement(&active_callbacks);
    const auto caller = reinterpret_cast<uintptr_t>(_ReturnAddress()) - core_base;
    uintptr_t result = 0;
    __try {
        if (caller == text_server_update_caller || caller == text_server_update_alternate_caller)
            capture_text_server_update(static_cast<const unsigned char*>(stored->object));
        result = original_text_server_update(context, stored, mode, flag);
    } __finally {
        _InterlockedDecrement(&active_callbacks);
    }
    return result;
}

static void ensure_text_server_hooks() {
    if (text_server_hooks_attempted) return;
    text_server_hooks_attempted = true;
    const MH_STATUS initialized = MH_Initialize();
    if (initialized != MH_OK && initialized != MH_ERROR_ALREADY_INITIALIZED) return;
    text_server_tls = TlsAlloc();
    if (text_server_tls == TLS_OUT_OF_INDEXES) return;

    struct Hook { uintptr_t rva; void* target; void** original; };
    const Hook hooks[] = {
        {text_task_rva, reinterpret_cast<void*>(&track_text_task), reinterpret_cast<void**>(&original_text_task)},
        {text_local_identity_rva, reinterpret_cast<void*>(&track_text_local_identity), reinterpret_cast<void**>(&original_text_local_identity)},
        {text_local_copy_rva, reinterpret_cast<void*>(&track_text_local_result), reinterpret_cast<void**>(&original_text_local_copy)},
        {text_server_update_rva, reinterpret_cast<void*>(&track_text_server_update), reinterpret_cast<void**>(&original_text_server_update)},
    };
    for (const auto& hook : hooks) {
        void* target = reinterpret_cast<void*>(core_base + hook.rva);
        if (MH_CreateHook(target, hook.target, hook.original) != MH_OK) return;
    }
    for (const auto& hook : hooks)
        if (MH_QueueEnableHook(reinterpret_cast<void*>(core_base + hook.rva)) != MH_OK) return;
    text_server_hooks_ready = MH_ApplyQueued() == MH_OK;
}

static void clear_text_server_hooks() {
    text_server_hooks_attempted = text_server_hooks_ready = false;
    if (text_server_tls != TLS_OUT_OF_INDEXES) {
        TlsFree(text_server_tls);
        text_server_tls = TLS_OUT_OF_INDEXES;
    }
    for (auto& pending : pending_text_server_ids) pending = {};
}
