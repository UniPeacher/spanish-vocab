plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

val defaultUrl: String = System.getenv("DEFAULT_URL") ?: "https://es.0910162.xyz:8443"
val defaultUser: String = System.getenv("DEFAULT_USER") ?: "uni"

android {
    namespace = "com.unipeacher.palabrahub"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.unipeacher.palabrahub"
        minSdk = 26
        targetSdk = 35
        versionCode = 1
        versionName = "1.0.0"

        buildConfigField("String", "DEFAULT_URL", "\"$defaultUrl\"")
        buildConfigField("String", "DEFAULT_USER", "\"$defaultUser\"")
    }

    signingConfigs {
        create("release") {
            val ks = System.getenv("KEYSTORE_FILE")
            if (!ks.isNullOrBlank()) {
                storeFile = file(ks)
                storePassword = System.getenv("KEYSTORE_PASSWORD")
                keyAlias = System.getenv("KEY_ALIAS")
                keyPassword = System.getenv("KEY_PASSWORD")
                storeType = "PKCS12"
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            isShrinkResources = false
            val ks = System.getenv("KEYSTORE_FILE")
            signingConfig = if (!ks.isNullOrBlank()) {
                signingConfigs.getByName("release")
            } else {
                signingConfigs.getByName("debug")
            }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    buildFeatures {
        buildConfig = true
    }
}

dependencies {
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.activity:activity-ktx:1.9.3")
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.webkit:webkit:1.12.1")
}
