package app.nathavaram.voters.store

import androidx.sqlite.db.SupportSQLiteDatabase
import androidx.sqlite.db.SupportSQLiteOpenHelper
import androidx.sqlite.db.framework.FrameworkSQLiteOpenHelperFactory
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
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

    @Test
    fun `migration 8 to 9 adds server_error_count and scrubs snapshot JSON`() {
        val db = openVersion(8) { database ->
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
                    `pending_absent_count` INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(`voter_id`)
                )
                """.trimIndent(),
            )
            database.execSQL(
                """
                CREATE TABLE `conflicts` (
                    `voter_id` TEXT NOT NULL, `kind` TEXT NOT NULL, `message` TEXT,
                    `detected_at` TEXT NOT NULL, `local_json` TEXT, `server_json` TEXT,
                    PRIMARY KEY(`voter_id`)
                )
                """.trimIndent(),
            )
            database.execSQL(
                """
                INSERT INTO `voters` (
                    voter_id, first_name, is_local, created_at, updated_at, revision, dirty,
                    pending_server_json, local_revision, pending_absent_count
                ) VALUES (
                    'ZZZ0000001', 'Leak', 0, 't', 't', 1, 0,
                    '{"first_name":"ServerPII","mobile":"9000000099"}', 1, 0
                )
                """.trimIndent(),
            )
            database.execSQL(
                """
                INSERT INTO `conflicts` (voter_id, kind, message, detected_at, local_json, server_json)
                VALUES (
                    'ZZZ0000001', 'conflict', 'x', 't',
                    '{"first_name":"LocalPII"}', '{"first_name":"ServerPII","mobile":"9000000099"}'
                )
                """.trimIndent(),
            )
        }
        Migrations.migrateV8ToV9(db)
        assertTrue("server_error_count" in columnsOf(db, "voters"))
        db.query("SELECT pending_server_json FROM voters WHERE voter_id = 'ZZZ0000001'").use { c ->
            assertTrue(c.moveToFirst())
            assertTrue(c.isNull(0))
        }
        db.query(
            "SELECT kind, message, local_json, server_json FROM conflicts WHERE voter_id = 'ZZZ0000001'",
        ).use { c ->
            assertTrue(c.moveToFirst())
            assertEquals("conflict", c.getString(0))
            assertTrue(c.getString(1).contains(Migrations.PRIVACY_UPGRADE_NOTE))
            val local = c.getString(2)
            assertTrue(local.contains("first_name"))
            assertTrue(local.contains("\"local_values\":{}"))
            assertFalse(local.contains("LocalPII"))
            assertTrue(c.isNull(3))
        }
        db.close()
    }

    @Test
    fun `migration 9 to 10 rewrites conflict local_json to names-only with privacy notice`() {
        val db = openVersion(9) { database ->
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
                    `pending_absent_count` INTEGER NOT NULL DEFAULT 0,
                    `server_error_count` INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(`voter_id`)
                )
                """.trimIndent(),
            )
            database.execSQL(
                """
                CREATE TABLE `conflicts` (
                    `voter_id` TEXT NOT NULL, `kind` TEXT NOT NULL, `message` TEXT,
                    `detected_at` TEXT NOT NULL, `local_json` TEXT, `server_json` TEXT,
                    PRIMARY KEY(`voter_id`)
                )
                """.trimIndent(),
            )
            database.execSQL(
                """
                INSERT INTO `conflicts` (voter_id, kind, message, detected_at, local_json, server_json)
                VALUES (
                    'ZZZ0000001', 'hard_deleted', 'Voter permanently deleted; your unsynced edit was discarded', 't',
                    '{"voter_id":"ZZZ0000001","changed_fields":["mobile","first_name"],"local_values":{"mobile":"9000000099","first_name":"Draft"}}',
                    '{"first_name":"Server"}'
                )
                """.trimIndent(),
            )
            database.execSQL(
                """
                INSERT INTO `conflicts` (voter_id, kind, message, detected_at, local_json, server_json)
                VALUES (
                    'ZZZ0000002', 'conflict', 'stale', 't',
                    '{"voter_id":"ZZZ0000002","changed_fields":["party"],"local_values":{"party":"BJP"}}',
                    NULL
                )
                """.trimIndent(),
            )
        }
        Migrations.migrateV9ToV10(db)
        db.query(
            "SELECT kind, message, local_json, server_json FROM conflicts WHERE voter_id = 'ZZZ0000001'",
        ).use { c ->
            assertTrue(c.moveToFirst())
            assertEquals("hard_deleted", c.getString(0))
            val message = c.getString(1)
            assertTrue(message.contains("Voter permanently deleted"))
            assertTrue(message.contains(Migrations.PRIVACY_UPGRADE_NOTE))
            val local = c.getString(2)
            assertTrue(local.contains("mobile"))
            assertTrue(local.contains("first_name"))
            assertTrue(local.contains("\"local_values\":{}"))
            assertFalse(local.contains("9000000099"))
            assertFalse(local.contains("Draft"))
            assertTrue(c.isNull(3))
        }
        db.query(
            "SELECT kind, message, local_json FROM conflicts WHERE voter_id = 'ZZZ0000002'",
        ).use { c ->
            assertTrue(c.moveToFirst())
            assertEquals("conflict", c.getString(0))
            assertTrue(c.getString(1).contains(Migrations.PRIVACY_UPGRADE_NOTE))
            val local = c.getString(2)
            assertTrue(local.contains("party"))
            assertTrue(local.contains("\"local_values\":{}"))
            assertFalse(local.contains("BJP"))
        }
        db.close()
    }

    @Test
    fun `migration 10 to 11 adds parked column`() {
        val db = openVersion(10) { database ->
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
                    `local_revision` INTEGER NOT NULL DEFAULT 0,
                    `pending_change_request_id` INTEGER,
                    `pending_approval_status` TEXT,
                    `pending_server_json` TEXT,
                    `pending_submitted_revision` INTEGER,
                    `pending_absent_count` INTEGER NOT NULL DEFAULT 0,
                    `server_error_count` INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(`voter_id`)
                )
                """.trimIndent(),
            )
            database.execSQL(
                """
                INSERT INTO `voters` (
                    voter_id, first_name, created_at, updated_at, revision, dirty
                ) VALUES ('ZZZ0000001', 'A', 't', 't', 1, 0)
                """.trimIndent(),
            )
        }
        Migrations.migrateV10ToV11(db)
        val columns = columnsOf(db, "voters")
        assertTrue("parked" in columns)
        db.query("SELECT parked FROM voters WHERE voter_id = 'ZZZ0000001'").use { c ->
            assertTrue(c.moveToFirst())
            assertEquals(0, c.getInt(0))
        }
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
