package app.nathavaram.voters.sync

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json

object SyncJson {
    val json: Json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = true
        explicitNulls = true
    }
}

object ResultStatus {
    const val APPLIED = "applied"
    const val CONFLICT = "conflict"
    const val VALIDATION_ERROR = "validation_error"

    /** The user role tried to change a field only an owner/admin may change (or to delete). Nothing was applied. */
    const val FORBIDDEN = "forbidden"

    /**
     * A regular user change was queued for Manager / Super Admin approval.
     * Nothing was written to voters. Keep the local edit, store [PushResult.changeRequestId],
     * and show Pending approval until the request is approved or rejected.
     */
    const val PENDING_APPROVAL = "pending_approval"

    /** Another request is already pending for this voter; keep the local draft dirty. */
    const val PENDING_EXISTS = "pending_exists"

    /** Temporary server/DB fault; keep dirty and retry on the next sync. */
    const val SERVER_ERROR = "server_error"
}

/** A voter as the server returns it (pull changes and `server_record`). `voter_id` is the key. */
@Serializable
data class VoterDto(
    @SerialName("voter_id") val voterId: String = "",
    val booth: String? = null,
    @SerialName("booth_s_no") val boothSNo: String? = null,
    val ward: String? = null,
    @SerialName("ward_s_no") val wardSNo: String? = null,
    @SerialName("first_name") val firstName: String = "",
    @SerialName("last_name") val lastName: String? = null,
    @SerialName("relative_name") val relativeName: String? = null,
    @SerialName("house_no") val houseNo: String? = null,
    val age: Int? = null,
    val street: String? = null,
    val mobile: String? = null,
    val caste: String? = null,
    val village: String? = null,
    val panchayath: String? = null,
    val mandal: String? = null,
    @SerialName("current_city") val currentCity: String? = null,
    @SerialName("is_local") val isLocal: Boolean = false,
    val party: String? = null,
    val constituency: String? = null,
    @SerialName("created_at") val createdAt: String = "",
    @SerialName("updated_at") val updatedAt: String = "",
    val revision: Long = 0,
    @SerialName("deleted_at") val deletedAt: String? = null,
    @SerialName("hard_deleted_at") val hardDeletedAt: String? = null,
    @SerialName("source_id") val sourceId: String? = null,
)

/** One full-snapshot item in `POST /api/sync/push`, keyed by `voter_id`. */
@Serializable
data class PushChange(
    @SerialName("voter_id") val voterId: String,
    @SerialName("updated_at") val updatedAt: String,
    @SerialName("created_at") val createdAt: String,
    val deleted: Boolean = false,
    @SerialName("base_revision") val baseRevision: Long? = null,
    val booth: String? = null,
    @SerialName("booth_s_no") val boothSNo: String? = null,
    val ward: String? = null,
    @SerialName("ward_s_no") val wardSNo: String? = null,
    @SerialName("first_name") val firstName: String,
    @SerialName("last_name") val lastName: String? = null,
    @SerialName("relative_name") val relativeName: String? = null,
    @SerialName("house_no") val houseNo: String? = null,
    val age: Int? = null,
    val street: String? = null,
    val mobile: String? = null,
    val caste: String? = null,
    val village: String? = null,
    val panchayath: String? = null,
    val mandal: String? = null,
    @SerialName("current_city") val currentCity: String? = null,
    @SerialName("is_local") val isLocal: Boolean = false,
    val party: String? = null,
    val constituency: String? = null,
)

@Serializable
data class PushRequest(
    @SerialName("device_id") val deviceId: String,
    val changes: List<PushChange>,
)

@Serializable
data class PushResult(
    @SerialName("voter_id") val voterId: String,
    val status: String,
    val message: String? = null,
    @SerialName("server_revision") val serverRevision: Long? = null,
    @SerialName("server_record") val serverRecord: VoterDto? = null,
    @SerialName("change_request_id") val changeRequestId: Long? = null,
)

/** Minimal change-request view so sync can clear local pending state after review. */
@Serializable
data class ChangeRequestDto(
    val id: Long,
    val status: String,
    @SerialName("review_note") val reviewNote: String? = null,
    @SerialName("voter_id") val voterId: String? = null,
    /** Stable code for hard-delete cancel; preferred over matching review_note text. */
    @SerialName("review_code") val reviewCode: String? = null,
)

/**
 * Minimized on-device pending / conflict projection (#72): voter id, base revision,
 * changed field names, and values only for fields the operator themselves changed.
 * Never stores a full server-side row.
 */
@Serializable
data class PendingMeta(
    @SerialName("voter_id") val voterId: String,
    @SerialName("base_revision") val baseRevision: Long? = null,
    @SerialName("local_revision") val localRevision: Long? = null,
    @SerialName("changed_fields") val changedFields: List<String> = emptyList(),
    /** Wire field name → operator value for changed fields only. */
    @SerialName("local_values") val localValues: Map<String, String?> = emptyMap(),
)

@Serializable
data class ChangeRequestPageDto(
    val items: List<ChangeRequestDto> = emptyList(),
    val total: Int = 0,
    val page: Int = 1,
    @SerialName("page_size") val pageSize: Int = 50,
)

@Serializable
data class PushResponse(
    @SerialName("server_time") val serverTime: String = "",
    @SerialName("server_revision") val serverRevision: Long = 0,
    val results: List<PushResult> = emptyList(),
)

@Serializable
data class PullResponse(
    @SerialName("server_time") val serverTime: String = "",
    @SerialName("server_revision") val serverRevision: Long = 0,
    val since: Long = 0,
    @SerialName("has_more") val hasMore: Boolean = false,
    val changes: List<VoterDto> = emptyList(),
)

@Serializable
data class LoginRequest(val username: String, val password: String)

@Serializable
data class LoginResponse(
    @SerialName("access_token") val accessToken: String,
    val username: String = "",
    val role: String = "",
)
