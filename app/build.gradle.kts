import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}

// Version comes from the release that was imported (tools/import_release.py writes release.properties).
val release = Properties().apply {
    val f = rootProject.file("release.properties")
    if (f.exists()) f.inputStream().use { load(it) }
}
val releaseVersion: String = release.getProperty("version", "0.0")
val pyVersion: String = providers.gradleProperty("ares.python").getOrElse("3.11")

android {
    namespace = "com.arespos.pos"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.arespos.pos"
        minSdk = 24
        targetSdk = 36
        // 1.95 -> 19500, 1.95.1 -> 19501; the Android build number follows the Windows release.
        versionCode = releaseVersion.split(".").let { p ->
            (p.getOrNull(0)?.toIntOrNull() ?: 0) * 10000 + (p.getOrNull(1)?.toIntOrNull() ?: 0) * 100 +
                (p.getOrNull(2)?.toIntOrNull() ?: 0)
        }.coerceAtLeast(1)
        versionName = "$releaseVersion-android"
        ndk {
            abiFilters += if (pyVersion <= "3.11") listOf("armeabi-v7a", "arm64-v8a", "x86_64")
                          else listOf("arm64-v8a", "x86_64")
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    buildFeatures { buildConfig = true }
}

kotlin {
    compilerOptions { jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17) }
}

chaquopy {
    defaultConfig {
        version = pyVersion
        // The release's pos/ package (copied in by tools/import_release.py, never edited) sits next to
        // android_platform/ in this folder.
        // pos/static holds the web pages: data files are extracted to app storage on first start.
    }
    sourceSets {
        getByName("main") {
            srcDir("src/main/python")
            srcDir("../build/release/python")
        }
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.17.0")
}
