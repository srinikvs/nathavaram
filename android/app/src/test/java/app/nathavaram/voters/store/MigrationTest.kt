package app.nathavaram.voters.store

import androidx.sqlite.db.SupportSQLiteDatabase
import androidx.sqlite.db.SupportSQLiteOpenHelper
import androidx.sqlite.db.framework.FrameworkSQLiteOpenHelperFactory
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34], application = android.app.Application::class)
class MigrationTest {

    @Test
    fun `migration 4 to 5 adds pending approval columns`() {
        val db = openVersion(4) { database ->
            database.execSQL(
                """
                CREATE TABLE `voters` (
                    `voter_id` TEXT NOT NULL, `booth` TEXT, `booth_s_no` TEXT, `ward` TEXT,
                    `ward_s_no` TEXT, `first_name` TEXT NOT NULL, `last_name` TEXT,
                    `relative_name` TEXT, `house_no` TEXT, `age` INTEGER, `street` TEXT,
                    `mobile` TEXT, `caste` TEXT, `village` TEXT, `panchayath` TEXT,
                    `mandal` TEXT, `current_city` TEXT, `is_local` INTEGER NOT NULL DEFAULT 0,
                    `party` TEXT, `constituency` TEXT, `created_at` TEXT NOT NULL,
                    `updated_at` TEXT NOT NULL, `revision` INTEGER NOT NULL,
                    `deleted_at` TEXT, `source_id` TEXT, `dirty` INTEGER NOT NULL,
                    PRIMARY KEY(`voter_id`)
                )
                """.trimIndent(),
            )
        }
        Migrations.migrateV4ToV5(db)
        val columns = columnsOf(db, "voters")
        assertTrue("pending_change_request_id" in columns)
        assertTrue("pending_approval_status" in columns)
        db.close()
    }

    @Test
    fun `migration 5 to 6 adds pending_server_json`() {
        val db = openVersion(5) { database ->
            database.execSQL(
                """
                CREATE TABLE `voters` (
                    `voter_id` TEXT NOT NULL, `booth` TEXT, `booth_s_no` TEXT, `ward` TEXT,
                    `ward_s_no` TEXT, `first_name` TEXT NOT NULL, `last_name` TEXT,
                    `relative_name` TEXT, `house_no` TEXT, `age` INTEGER, `street` TEXT,
                    `mobile` TEXT, `caste` TEXT, `village` TEXT, `panchayath` TEXT,
                    `mandal` TEXT, `current_city` TEXT, `is_local` INTEGER NOT NULL DEFAULT 0,
                    `party` TEXT, `constituency` TEXT, `created_at` TEXT NOT NULL,
                    `updated_at` TEXT NOT NULL, `revision` INTEGER NOT NULL,
                    `deleted_at` TEXT, `source_id` TEXT, `dirty` INTEGER NOT NULL,
                    `pending_change_request_id` INTEGER, `pending_approval_status` TEXT,
                    PRIMARY KEY(`voter_id`)
                )
                """.trimIndent(),
            )
        }
        Migrations.MIGRATION_5_6.migrate(db)
        assertTrue("pending_server_json" in columnsOf(db, "voters"))
        db.close()
    }

    @Test
    fun `migration 6 to 7 adds local_revision and pending_submitted_revision`() {
        val db = openVersion(6) { database ->
            database.execSQL(
                """
                CREATE TABLE `voters` (
                    `voter_id` TEXT NOT NULL, `booth` TEXT, `booth_s_no` TEXT, `ward` TEXT,
                    `ward_s_no` TEXT, `first_name` TEXT NOT NULL, `last_name` TEXT,
                    `relative_name` TEXT, `house_no` TEXT, `age` INTEGER, `street` TEXT,
                    `mobile` TEXT, `caste` TEXT, `village` TEXT, `panchayath` TEXT,
                    `mandal` TEXT, `current_city` TEXT, `is_local` INTEGER NOT NULL DEFAULT 0,
                    `party` TEXT, `constituency` TEXT, `created_at` TEXT NOT NULL,
                    `updated_at` TEXT NOT NULL, `revision` INTEGER NOT NULL,
                    `deleted_at` TEXT, `source_id` TEXT, `dirty` INTEGER NOT NULL,
                    `pending_change_request_id` INTEGER, `pending_approval_status` TEXT,
                    `pending_server_json` TEXT,
                    PRIMARY KEY(`voter_id`)
                )
                """.trimIndent(),
            )
        }
        Migrations.migrateV6ToV7(db)
        val columns = columnsOf(db, "voters")
        assertTrue("local_revision" in columns)
        assertTrue("pending_submitted_revision" in columns)
        db.close()
    }

    @Test
    fun `migration 7 to 8 adds pending_absent_count`() {
        val db = openVersion(7) { database ->
            database.execSQL(
                """
                CREATE TABLE `voters` (
                    `voter_id` TEXT NOT NULL, `booth` TEXT, `booth_s_no` TEXT, `ward` TEXT,
                    `ward_s_no` TEXT, `first_name` TEXT NOT NULL, `last_name` TEXT,
                    `relative_name` TEXT, `house_no` TEXT, `age` INTEGER, `street` TEXT,
                    `mobile` TEXT, `caste` TEXT, `village` TEXT, `panchayath` TEXT,
                    `mandal` TEXT, `current_city` TEXT, `is_local` INTEGER NOT NULL DEFAULT 0,
                    `party` TEXT, `constituency` TEXT, `created_at` TEXT NOT NULL,
                    `updated_at` TEXT NOT NULL, `revision` INTEGER NOT NULL,
                    `deleted_at` TEXT, `source_id` TEXT, `dirty` INTEGER NOT NULL,
                    `pending_change_request_id` INTEGER, `pending_approval_status` TEXT,
                    `pending_server_json` TEXT,
                    `local_revision` INTEGER NOT NULL DEFAULT 0,
                    `pending_submitted_revision` INTEGER,
                    PRIMARY KEY(`voter_id`)
                )
                """.trimIndent(),
            )
        }
        Migrations.migrateV7ToV8(db)
        assertTrue("pending_absent_count" in columnsOf(db, "voters"))
        db.close()
    }

    private fun openVersion(version: Int, onCreate: (SupportSQLiteDatabase) -> Unit): SupportSQLiteDatabase {
        val helper = FrameworkSQLiteOpenHelperFactory().create(
            SupportSQLiteOpenHelper.Configuration.builder(ApplicationProvider.getApplicationContext())
                .name(null)
                .callback(
                    object : SupportSQLiteOpenHelper.Callback(version) {
                        override fun onCreate(db: SupportSQLiteDatabase) = onCreate(db)
                        override fun onUpgrade(db: SupportSQLiteDatabase, oldVersion: Int, newVersion: Int) = Unit
                    },
                )
                .build(),
        )
        return helper.writableDatabase
    }

    private fun columnsOf(db: SupportSQLiteDatabase, table: String): Set<String> {
        val names = linkedSetOf<String>()
        db.query("PRAGMA table_info(`$table`)").use { c ->
            val nameIdx = c.getColumnIndexOrThrow("name")
            while (c.moveToNext()) names += c.getString(nameIdx)
        }
        return names
    }
}
