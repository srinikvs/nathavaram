package app.nathavaram.voters.sync

import app.nathavaram.voters.store.VoterEntity

/**
 * Single table of wire field names + entity/DTO accessors (#75 M8).
 * Used by PendingMeta encoding, conflict migration, and ConflictDiff labels.
 */
object VoterFields {
    data class Spec(
        val wire: String,
        val fromEntity: (VoterEntity) -> String?,
        val fromDto: (VoterDto) -> String?,
    )

    val ALL: List<Spec> = listOf(
        Spec("booth", { it.booth }, { it.booth }),
        Spec("booth_s_no", { it.boothSNo }, { it.boothSNo }),
        Spec("ward", { it.ward }, { it.ward }),
        Spec("ward_s_no", { it.wardSNo }, { it.wardSNo }),
        Spec("first_name", { it.firstName }, { it.firstName }),
        Spec("last_name", { it.lastName }, { it.lastName }),
        Spec("relative_name", { it.relativeName }, { it.relativeName }),
        Spec("house_no", { it.houseNo }, { it.houseNo }),
        Spec("age", { it.age?.toString() }, { it.age?.toString() }),
        Spec("street", { it.street }, { it.street }),
        Spec("mobile", { it.mobile }, { it.mobile }),
        Spec("caste", { it.caste }, { it.caste }),
        Spec("village", { it.village }, { it.village }),
        Spec("panchayath", { it.panchayath }, { it.panchayath }),
        Spec("mandal", { it.mandal }, { it.mandal }),
        Spec("current_city", { it.currentCity }, { it.currentCity }),
        Spec(
            "is_local",
            { if (it.isLocal) "true" else "false" },
            { if (it.isLocal) "true" else "false" },
        ),
        Spec("party", { it.party }, { it.party }),
        Spec("constituency", { it.constituency }, { it.constituency }),
    )

    val WIRE_NAMES: List<String> = ALL.map { it.wire }
}
