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
val licence: String = release.getProperty("licence", "off")
val webRewrite: String = release.getProperty("web_rewrite", "off")
val pyVersion: String = providers.gradleProperty("ares.python").getOrElse("3.11")

// Release signing: keystore.properties at the top of the repository (never committed) names the keystore.
// KEEP THAT KEYSTORE SAFE: licences are tied to ANDROID_ID, which changes with the signing key, and an APK
// signed with another key can't update an installed one.
val keystore = Properties().apply {
    val f = rootProject.file("keystore.properties")
    if (f.exists()) f.inputStream().use { load(it) }
}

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

    signingConfigs {
        create("release") {
            if (keystore.isNotEmpty()) {
                storeFile = rootProject.file(keystore.getProperty("storeFile"))
                storePassword = keystore.getProperty("storePassword")
                keyAlias = keystore.getProperty("keyAlias")
                keyPassword = keystore.getProperty("keyPassword")
            }
        }
    }

    buildTypes {
        release {
            if (keystore.isNotEmpty()) signingConfig = signingConfigs.getByName("release")
            // R8: shrink and rename the Kotlin side. Chaquopy brings its own keep rules; ours are in proguard-rules.pro.
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
            isDebuggable = false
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
    // QR codes and barcodes drawn by the app for picture-only printers (Star TSP100 in the Elo PayPoint). Pure Java.
    implementation("com.google.zxing:core:3.5.3")
    implementation("androidx.documentfile:documentfile:1.0.1")   // USB backup drive through the folder picker
}

// A build with licensing off (tools/import_release.py --dev) can never become a release APK.
gradle.taskGraph.whenReady {
    val releaseBuild = allTasks.any { it.name.contains("Release") && it.project == project }
    if (releaseBuild && licence == "off") {
        throw GradleException("This import has licensing OFF (--dev). Import with the licence public key before a release build.")
    }
    if (releaseBuild && webRewrite == "off") {
        throw GradleException("This import skipped the web rewrite for old tablets (--no-web-rewrite, or an old import). Import again with node/esbuild before a release build.")
    }
}
