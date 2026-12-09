package com.fahadali.oneos.core.safety

import org.junit.Assume.assumeTrue
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.util.zip.ZipFile

/**
 * Gates the minimal dex reader (rewrite 10) on a real framework jar: set
 * ONEOS_REAL_DEX_JAR to a services.jar (or a classes*.dex) from a phone of
 * the family under test. Skipped everywhere else. Cross-checks the derived
 * codes against d8/dexdump-free ground truth: TRANSACTION_createUserData=1
 * and TRANSACTION_destroyUserData=2 are stable across every known IInstalld
 * revision, and the full table must be problem-free.
 */
class HostInstalldRealDexTest {
    @Test
    fun realFrameworkJarDerivesCleanly() {
        val path = System.getenv("ONEOS_REAL_DEX_JAR")
        assumeTrue("ONEOS_REAL_DEX_JAR not set", !path.isNullOrEmpty())
        val file = File(path)
        assumeTrue("ONEOS_REAL_DEX_JAR does not exist: $path", file.isFile)
        val dexBytes = if (path.endsWith(".dex")) {
            file.readBytes()
        } else {
            ZipFile(file).use { zip ->
                val entry = zip.entries().toList()
                    .filter { Regex("""^classes(\d*)\.dex$""").matches(it.name) }
                    .sortedBy { it.name }
                    .firstOrNull { e ->
                        try {
                            zip.getInputStream(e).use { it.readBytes() }.let { HostInstalldTable.read(it) != null }
                        } catch (ex: Exception) {
                            false
                        }
                    }
                requireNotNull(entry) { "no classes*.dex with IInstalld\$Stub in $path" }
                zip.getInputStream(entry).use { it.readBytes() }
            }
        }
        val table = HostInstalldTable.read(dexBytes)
        assertTrue("IInstalld\$Stub not found in $path", table != null)
        assertTrue("problems: ${table!!.problems}", table.problems.isEmpty())
        assertTrue("expected a full installd table, got ${table.methods.size} methods", table.methods.size >= 40)
        val byName = table.methods.associateBy { it.name }
        assertTrue("createUserData=${byName["createUserData"]?.code}", byName["createUserData"]?.code == 1)
        assertTrue("destroyUserData=${byName["destroyUserData"]?.code}", byName["destroyUserData"]?.code == 2)
        assertTrue("codes must be strictly increasing with unique values",
            table.methods.map { it.code }.let { it == it.sorted() && it.size == it.toSet().size })
    }
}
