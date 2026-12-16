<?php
// Start the timer at the earliest possible moment
define('PAGE_START_TIME', microtime(true));

// Prevent BFCache from caching protected pages
header('Cache-Control: no-store, no-cache, must-revalidate, max-age=0');
header('Pragma: no-cache');
header('Expires: Thu, 01 Jan 1970 00:00:00 GMT');

$serverTheme = [];
$uiPreferences = [];
require_once $_SERVER['DOCUMENT_ROOT'] . '/src/config/themes.php';
require_once __DIR__ . '/../lib/core/Appearance.class.php';
require_once __DIR__ . '/../lib/core/SiteFont.class.php';
require_once __DIR__ . '/../api/chat/_chat_common.php';
$appearance = Appearance::get();

$isAdmin = false;
$chatCallMode = 'off';
$chatCallUiEnabled = false;    // modal + incoming markup shipped to the browser
$chatCallBtnVisible = false;   // call start button in the chat header
if (Session::getAuthStatus() == Constants::STATUS_LOGGEDIN) {
    $user = Session::getUser();
    if ($user) {
        $serverTheme = $user->getThemePreferences() ?? [];
        $uiPreferences = $user->getUiPreferences() ?? [];
        $isAdmin = chat_can_start_call();
        // Video-call access mode (Admin → Settings → Chat Settings,
        // src/config/chat.json). 'off' ships ZERO call code to the browser;
        // the real enforcement lives in /api/chat/call-signal.php.
        $chatCallMode = chat_call_access();
        $chatCallUiEnabled = $chatCallMode !== ChatSettings::MODE_OFF;
        $chatCallBtnVisible = $chatCallUiEnabled
            && ($chatCallMode === ChatSettings::MODE_PUBLIC || $isAdmin);
    }
}

$coreUiTheme = $appearance['force_color_mode'] !== '' ? $appearance['force_color_mode'] : ($serverTheme['theme'] ?? 'dark');
if ($coreUiTheme === 'auto') {
    // Default to dark server-side if auto, JS will correct it
    $coreUiTheme = 'dark';
}

$isPublicPage = defined('IS_PUBLIC_PAGE');

// Signed-out profile pages take their wallpaper from Admin → Appearance:
// either one fixed background for every public URL, or the profile owner's
// own saved choice. Everywhere else it is still "locked → the viewer's → default".
$mode = $isPublicPage
    ? Appearance::resolvePublicMode(Session::get('profile_owner_email') ?: null)
    : Appearance::resolveMode($serverTheme['mode'] ?? null);

// Public URL background blur: the "Visual Blur" switch in Admin → Appearance →
// Public URL background. It is the ONLY thing that drives blur on public pages
// (signed-out /news, /@username): the Background card's visual_blur_default
// must never leak into them. It turns on the frosted-glass panels — the same
// look a signed-in user gets from Visual Blur. The wallpaper image itself is
// deliberately NOT filtered; blurring it stacked a second blur on top.
$publicBgBlur = ($appearance['public_bg_blur'] ?? '0') === '1';

// Visual blur (glass panels) everywhere else: the viewer's own saved
// preference wins, otherwise the Background card's default (first login).
$defaultBlur = $appearance['visual_blur_default'] !== '0' ? 'true' : 'false';
$isGlassMode = $isPublicPage
    ? $publicBgBlur
    : (($uiPreferences['visual_blur'] ?? $defaultBlur) !== 'false');
$isSidebarNarrow = ($uiPreferences['sidebar_unfoldable'] ?? 'false') === 'true';
$isSidebarHidden = ($uiPreferences['sidebar_hidden'] ?? 'false') === 'true';

$uiTheme = $appearance['ui_theme'] ?? 'coreui';
$htmlClasses = [];
if ($mode === 'plain') $htmlClasses[] = 'mode-plain';
if ($isSidebarNarrow) $htmlClasses[] = 'sidebar-init-narrow';
if ($isSidebarHidden) $htmlClasses[] = 'sidebar-init-hidden';
$classString = implode(' ', $htmlClasses);
?>
<!DOCTYPE html>
<html lang="en" data-coreui-theme="<?= $coreUiTheme ?>" data-ui-theme="<?= $uiTheme ?>" class="<?= $classString ?>">

<head>
    <meta charset="utf-8">
    <meta http-equiv="X-UA-Compatible" content="IE=edge">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, shrink-to-fit=no">
    <meta name="csrf-token" content="<?= Session::csrfToken() ?>">
    <title><?= Session::$pageTitle ?></title>
    <link rel="icon" type="image/png" href="<?= Session::favicon() ?>">
    <link rel="shortcut icon" type="image/png" href="<?= Session::favicon() ?>">

    <script type="text/javascript">
    // Prevent BFCache from showing stale logged-in pages when pressing browser Back button
    window.addEventListener('pageshow', function(event) {
        if (event.persisted) {
            window.location.reload();
        }
    });

    // Pre-load themes to prevent slow visual blur application on page load
    window.TOM_THEMES = <?= json_encode($tomThemes) ?>;
    
    // window.addEventListener('load', function() {
    //     // Wait 2000 milliseconds (2 seconds) AFTER the page loads to inject the tracker.
    //     // This guarantees the browser stops the loading spinner completely.
    //     setTimeout(function() {
    //         (function(c,l,a,r,i,t,y){
    //             c[a]=c[a]||function(){(c[a].q=c[a].q||[]).push(arguments)};
    //             t=l.createElement(r);t.async=1;t.src="https://www.clarity.ms/tag/"+i;
    //             y=l.getElementsByTagName(r)[0];y.parentNode.insertBefore(t,y);
    //         })(window, document, "clarity", "script", "xf2vp1zlg2");
    //     }, 2000); 
    // });
    </script>
    <script>
        /**
         * HTMX SPA Compatibility Helper
         * Ensures JS initializes both on direct hits and HTMX swaps.
         */
        window.onPageLoad = function(callback) {
            document.addEventListener('DOMContentLoaded', callback);
            document.addEventListener('htmx:afterSettle', callback);
        };

        /**
         * Fast-track state recovery to prevent UI Flicker
         * Runs before ANY CSS is parsed to eliminate flashes
         */
        (function() {
            // Global Environment Configuration
            window.SERVER_IP = "<?= \TomLabs\Core\Env::get('SERVER_IP') ?>";

            // 0. Background Theme Data will be fetched dynamically
            window.TomBGThemes = {};

            // 1. Sync Server Preferences to LocalStorage (Server is Source of Truth)
            const serverTheme = <?= json_encode($serverTheme) ?>;

            // Admin appearance controls (Admin → Settings → Appearance)
            window.RESOLVED_BG_MODE   = <?= json_encode($mode) ?>;
            window.FORCED_BG_MODE     = <?= json_encode($appearance['force_mode'] !== '' ? $appearance['force_mode'] : null) ?>;
            window.FORCED_COLOR_MODE  = <?= json_encode($appearance['force_color_mode'] !== '' ? $appearance['force_color_mode'] : null) ?>;
            window.DISABLED_BG_MODES  = <?= json_encode($appearance['disabled_modes']) ?>;
            // Public (signed-out) pages: RESOLVED_BG_MODE already is the admin's
            // public choice, so JS must apply it and never touch the stored one.
            window.BG_MODE_LOCKED     = <?= json_encode($isPublicPage ? 1 : 0) ?>;

            if (window.BG_MODE_LOCKED) {
                // leave localStorage alone — it belongs to the signed-in account
            } else if (serverTheme && serverTheme.mode) localStorage.setItem('tom-labs-bg-mode', window.RESOLVED_BG_MODE);
            else if (!localStorage.getItem('tom-labs-bg-mode')) localStorage.setItem('tom-labs-bg-mode', window.RESOLVED_BG_MODE);
            if (serverTheme && serverTheme.plain_color) localStorage.setItem('tom-labs-plain-color', serverTheme.plain_color);
            if (serverTheme && serverTheme.custom_slots && Array.isArray(serverTheme.custom_slots)) {
                serverTheme.custom_slots.forEach((color, i) => {
                    if (color) localStorage.setItem('tom-labs-custom-color-' + i, color);
                });
            }
            if (serverTheme && serverTheme.accent_color) localStorage.setItem('tom-labs-accent-color', serverTheme.accent_color);
            if (serverTheme && serverTheme.custom_themes && Array.isArray(serverTheme.custom_themes)) {
                serverTheme.custom_themes.forEach((theme, i) => {
                    if (theme) localStorage.setItem('tom-labs-custom-theme-' + i, theme);
                });
            }

            // 2. Apply Theme & Layout State immediately to DOM
            let savedTheme = window.FORCED_COLOR_MODE || localStorage.getItem('tom-labs-theme') || serverTheme.theme || 'dark';
            let themeToApply = (savedTheme === 'auto') ?
                (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light') :
                savedTheme;
            document.documentElement.setAttribute('data-coreui-theme', themeToApply);
            
            const isHidden = localStorage.getItem('tom-labs-sidebar-hidden') === 'true';
            if (isHidden) document.documentElement.classList.add('sidebar-init-hidden');
            
        })();
    </script>

    <?php
    $plainColorDark = $serverTheme['plain_color'] ?? '#1a2a1a';
    $plainColorLight = $serverTheme['plain_color_light'] ?? '#f0fff4';
    $accentColor = $serverTheme['accent_color'] ?? '#51b355';

    function tomHexToRgb($hex) {
        $hex = ltrim($hex, '#');
        if (strlen($hex) == 3) $hex = $hex[0].$hex[0].$hex[1].$hex[1].$hex[2].$hex[2];
        if (strlen($hex) !== 6) return [0,0,0];
        return [hexdec(substr($hex,0,2)), hexdec(substr($hex,2,2)), hexdec(substr($hex,4,2))];
    }
    function tomRgbToHex($r, $g, $b) {
        return sprintf("#%02x%02x%02x", max(0,min(255,round($r))), max(0,min(255,round($g))), max(0,min(255,round($b))));
    }
    function tomAdjustBright($hex, $amt) {
        $rgb = tomHexToRgb($hex);
        return tomRgbToHex($rgb[0]+$amt, $rgb[1]+$amt, $rgb[2]+$amt);
    }
    function tomShiftHue($hex, $degree) {
        $rgb = tomHexToRgb($hex);
        $r = $rgb[0]/255; $g = $rgb[1]/255; $b = $rgb[2]/255;
        $max = max($r, $g, $b); $min = min($r, $g, $b);
        $l = ($max + $min) / 2;
        $d = $max - $min;
        if ($max == $min) { $h = $s = 0; }
        else {
            $s = $l > 0.5 ? $d / (2 - $max - $min) : $d / ($max + $min);
            switch ($max) {
                case $r: $h = ($g - $b) / $d + ($g < $b ? 6 : 0); break;
                case $g: $h = ($b - $r) / $d + 2; break;
                case $b: $h = ($r - $g) / $d + 4; break;
            }
            $h /= 6;
        }
        $h = fmod($h + ($degree/360), 1.0);
        if ($h < 0) $h += 1.0;
        
        if ($s == 0) { $r = $g = $b = $l; }
        else {
            $hue2rgb = function($p, $q, $t) {
                if($t < 0) $t += 1; if($t > 1) $t -= 1;
                if($t < 1/6) return $p + ($q - $p) * 6 * $t;
                if($t < 1/2) return $q;
                if($t < 2/3) return $p + ($q - $p) * (2/3 - $t) * 6;
                return $p;
            };
            $q = $l < 0.5 ? $l * (1 + $s) : $l + $s - $l * $s;
            $p = 2 * $l - $q;
            $r = $hue2rgb($p, $q, $h + 1/3);
            $g = $hue2rgb($p, $q, $h);
            $b = $hue2rgb($p, $q, $h - 1/3);
        }
        return tomRgbToHex($r*255, $g*255, $b*255);
    }

    // Color utils have been moved below CSS to ensure specificity.
    ?>

    <!-- Professional SEO Meta Tags -->
    <?php
    require_once __DIR__ . '/../lib/core/SiteSeo.class.php';
    $seoTitle = Session::$pageTitle ?? SiteSeo::title();
    $seoDesc = Session::get('seo_description', SiteSeo::description());
    $seoKeywords = Session::get('seo_keywords', SiteSeo::keywords());
    $seoAuthor = Session::get('seo_author', SiteSeo::author());
    $seoUrl = (get_config('app_url') ?: ("https://" . ($_SERVER['HTTP_HOST'] ?? 'localhost')) . ($_SERVER['REQUEST_URI'] ?? '/'));
    $seoImage = Session::get('seo_image', (get_config('app_url') ?: ("https://" . ($_SERVER['HTTP_HOST'] ?? 'localhost'))) . "/assets/images/og-image.jpg");
    ?>
    <meta name="description" content="<?= htmlspecialchars($seoDesc) ?>">
    <meta name="keywords" content="<?= htmlspecialchars($seoKeywords) ?>">
    <meta name="author" content="<?= htmlspecialchars($seoAuthor) ?>">
    <link rel="canonical" href="<?= htmlspecialchars($seoUrl) ?>">

    <!-- JSON-LD Structured Data for Google -->
    <script type="application/ld+json">
    {
      "@context": "https://schema.org",
      "@type": "SoftwareApplication",
      "name": "<?= htmlspecialchars(Session::siteName()) ?>",
      "operatingSystem": "Web, Windows, macOS, Linux",
      "applicationCategory": "DeveloperApplication",
      "creator": {
        "@type": "Person",
        "name": "<?= htmlspecialchars(SiteSeo::author()) ?>"
      },
      "description": "<?= htmlspecialchars($seoDesc) ?>",
      "url": "<?= htmlspecialchars($seoUrl) ?>"
    }
    </script>

    <!-- Open Graph / Facebook -->
    <meta property="og:type" content="website">
    <meta property="og:url" content="<?= htmlspecialchars($seoUrl) ?>">
    <meta property="og:title" content="<?= htmlspecialchars($seoTitle) ?>">
    <meta property="og:description" content="<?= htmlspecialchars($seoDesc) ?>">
    <meta property="og:image" content="<?= htmlspecialchars($seoImage) ?>">

    <!-- Twitter -->
    <meta property="twitter:card" content="summary_large_image">
    <meta property="twitter:url" content="<?= htmlspecialchars($seoUrl) ?>">
    <meta property="twitter:title" content="<?= htmlspecialchars($seoTitle) ?>">
    <meta property="twitter:description" content="<?= htmlspecialchars($seoDesc) ?>">
    <meta property="twitter:image" content="<?= htmlspecialchars($seoImage) ?>">

    <!-- Professional Typography -->
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link rel="preconnect" href="https://cdn.jsdelivr.net" crossorigin>
    <link rel="dns-prefetch" href="https://cdnjs.cloudflare.com">
    <!-- Preload critical sidebar fonts so they're ready before first paint (kills font-swap layout "shake") -->
    <?php $siteFontPreload = SiteFont::preloadUrl(); ?>
    <?php if ($siteFontPreload !== null): ?>
    <link rel="preload" href="<?= $siteFontPreload ?>" as="font" type="font/woff2" crossorigin>
    <?php endif; ?>
    <link rel="preload" href="https://cdn.jsdelivr.net/npm/boxicons@2.1.4/fonts/boxicons.woff2" as="font" type="font/woff2" crossorigin>
    <link href="<?= SiteFont::googleUrl() ?>" rel="stylesheet">
    
    <link rel="stylesheet" href="<?= Session::cacheCDN('/assets/css/app.css') ?>&t=<?= time() ?>">
    <link rel="stylesheet" href="<?= Session::cacheCDN('/assets/css/htmx-progress.css') ?>">

    <?php foreach (Session::$customCss as $css): ?>
    <link rel="stylesheet" href="<?= Session::cacheCDN($css) ?>">
    <?php endforeach; ?>

    <link href='https://cdn.jsdelivr.net/npm/boxicons@2.1.4/css/boxicons.min.css' rel='stylesheet'>
    <!-- Override boxicons @font-face with font-display:block: swap would paint fallback (glyphless) boxes = tofu □ on first paint.
         Sidebar icon slots are fixed 1rem×1rem (no layout dependency on the font) and the woff2 is preloaded above,
         so block only keeps glyphs invisible for the (short) fetch, then they appear — no tofu, no layout shift. -->
    <style>
        @font-face {
            font-family: boxicons;
            font-weight: 400;
            font-style: normal;
            font-display: block;
            src: url("https://cdn.jsdelivr.net/npm/boxicons@2.1.4/fonts/boxicons.woff2") format("woff2"),
                 url("https://cdn.jsdelivr.net/npm/boxicons@2.1.4/fonts/boxicons.woff") format("woff");
        }
    </style>
    <script src="https://cdn.jsdelivr.net/npm/chart.js/dist/chart.umd.min.js"></script>

    <script src="https://cdn.jsdelivr.net/npm/@coreui/chartjs/dist/js/coreui-chartjs.js"></script>
    <script src="https://cdnjs.cloudflare.com/ajax/libs/stomp.js/2.3.3/stomp.min.js"></script>
    <script>
      window.MQ_CREDENTIALS = {
        user: <?= json_encode(get_config('amqp_web_user') ?? '') ?>,
        pass: <?= json_encode(get_config('amqp_web_pass') ?? '') ?>
      };
    </script>
    <script src="https://cdnjs.cloudflare.com/ajax/libs/parallax/3.1.0/parallax.min.js"></script>
    
    <!-- HTMX for SPA Navigation -->
    <script src="https://cdn.jsdelivr.net/npm/htmx.org@2.0.10/dist/htmx.min.js"></script>
    <script src="https://cdn.jsdelivr.net/npm/htmx-ext-head-support@2.0.4/head-support.js" defer></script>

    <?php
    $mode = $isPublicPage
        ? Appearance::resolvePublicMode(Session::get('profile_owner_email') ?: null)
        : Appearance::resolveMode($serverTheme['mode'] ?? null);

    require_once __DIR__ . '/tom_color_utils.php';
    require_once __DIR__ . '/../config/themes.php';

    $assets = [];

    if ($mode === 'plain') {
        $themeColor = $plainColorDark;
        // Dark Mode logic for Plain
        $safeColorDark = tomEnsureDarkness($themeColor, 0.2);
        $c1Dark = tomAdjustColorLightness($safeColorDark, -10);
        $c2Dark = $safeColorDark;
        $c3Dark = tomAdjustColorLightness($safeColorDark, 8);
        $c4Dark = tomAdjustColorLightness($safeColorDark, 15);
        $c5Dark = tomAdjustColorLightness($safeColorDark, 5);
        $c6Dark = $safeColorDark;
        $c7Dark = tomAdjustColorLightness($safeColorDark, -5);
        
        $glassBgDark = tomHexToRgbaString($safeColorDark, 0.88);
        $glassBgSolidDark = tomHexToRgbaString($safeColorDark, 0.96);
        $cardBgDark = tomHexToRgbaString(tomAdjustColorLightness($safeColorDark, 6), 0.65);
        $cardBgSolidDark = tomHexToRgbaString(tomAdjustColorLightness($safeColorDark, 5), 0.98);
        $bodyBgDark = tomAdjustColorLightness($safeColorDark, 3);
        $sidebarBgDark = tomHexToRgbaString($safeColorDark, 0.98);
        $headerBgDark = tomHexToRgbaString($safeColorDark, 0.92);

        $primaryRgb = implode(',', tomHexToRgbArray($accentColor));

        // Light Mode logic for Plain
        $safeColorLight = tomEnsureLightness($themeColor, 0.95);
        $baseLight = tomEnsureLightness($themeColor, 0.98);
        $c1Light = "#ffffff";
        $c2Light = $baseLight;
        $c3Light = tomAdjustColorLightness($baseLight, -2);
        $c4Light = tomAdjustColorLightness($baseLight, -5);
        $c5Light = "#ffffff";
        $c6Light = $baseLight;
        $c7Light = tomAdjustColorLightness($baseLight, -3);
        
        $glassBgLight = "#ffffff";
        $glassBgSolidLight = "#ffffff";
        $cardBgLight = "#ffffff";
        $cardBgSolidLight = "#ffffff";
        $bodyBgLight = $safeColorLight;
        $sidebarBgLight = "#ffffff";
        $headerBgLight = "#ffffff";
    } else {
        $themeConfig = $tomThemes[$mode] ?? $tomThemes['spiderman'];
        $themeColor = $themeConfig['color'] ?? '#0b1e36';
        $accentColor = $themeConfig['primary'] ?? tomAdjustColorLightness($themeColor, 40);
        $assets = $themeConfig['assets'] ?? [];

        // Dark Mode logic for Image Themes
        $safeColorDark = tomEnsureDarkness($themeColor, 0.15);
        $c1Dark = tomAdjustColorLightness($safeColorDark, -5);
        $c2Dark = $safeColorDark;
        $c3Dark = tomAdjustColorLightness($safeColorDark, 5);
        $c4Dark = tomAdjustColorLightness($safeColorDark, 10);
        $c5Dark = $c4Dark;
        $c6Dark = $c4Dark;
        $c7Dark = $c4Dark;
        
        $glassBgDark = tomHexToRgbaString($safeColorDark, 1.0);
        $glassBgSolidDark = tomHexToRgbaString($safeColorDark, 1.0);
        $cardBgDark = tomHexToRgbaString($safeColorDark, 1.0);
        $cardBgSolidDark = tomHexToRgbaString($safeColorDark, 1.0);
        $bodyBgDark = $safeColorDark;
        $sidebarBgDark = tomHexToRgbaString($safeColorDark, 1.0);
        $headerBgDark = tomHexToRgbaString($safeColorDark, 1.0);
        
        $primaryRgb = implode(',', tomHexToRgbArray($accentColor));

        // Light Mode logic for Image Themes (Fallback approximation)
        $safeColorLight = tomEnsureLightness($themeColor, 0.8);
        $c1Light = "#ffffff";
        $c2Light = "#f8f9fa";
        $c3Light = "#ffffff";
        $c4Light = "#f0f2f5";
        $c5Light = "#ffffff";
        $c6Light = "#ffffff";
        $c7Light = "#ffffff";
        
        $glassBgLight = "rgba(255, 255, 255, 0.79)";
        $glassBgSolidLight = tomHexToRgbaString(tomEnsureLightness($themeColor, 0.92), 0.94);
        $cardBgLight = "rgba(255, 255, 255, 0.7)";
        $cardBgSolidLight = tomHexToRgbaString(tomEnsureLightness($themeColor, 0.96), 0.94);
        $bodyBgLight = $safeColorLight;
        $sidebarBgLight = "rgba(255, 255, 255, 0.6)";
        $headerBgLight = "rgba(255, 255, 255, 0.4)";
    }
    ?>
    <!-- Inject perfectly calculated gradient on the server to prevent ANY flash -->
    <!-- PLACED AFTER APP.CSS TO OVERRIDE DEFAULTS -->
    <style id="swatch-server-css">
        html[data-coreui-theme="dark"] {
            --c1: <?= $c1Dark ?>;
            --c2: <?= $c2Dark ?>;
            --c3: <?= $c3Dark ?>;
            --c4: <?= $c4Dark ?>;
            --c5: <?= $c5Dark ?>;
            --c6: <?= $c6Dark ?>;
            --c7: <?= $c7Dark ?>;
            --glass-bg: <?= $glassBgDark ?>;
            --glass-bg-solid: <?= $glassBgSolidDark ?>;
            --cui-card-bg: <?= $cardBgDark ?>;
            --cui-card-bg-solid: <?= $cardBgSolidDark ?>;
            --cui-sidebar-bg: <?= $sidebarBgDark ?>;
            --cui-header-bg: <?= $headerBgDark ?>;
            --accent-color: <?= $accentColor ?>;
            --cui-primary: <?= $accentColor ?>;
            --cui-primary-rgb: <?= $primaryRgb ?>;
            --cui-body-bg: <?= $bodyBgDark ?>;
        }
        html[data-coreui-theme="light"] {
            --c1: <?= $c1Light ?>;
            --c2: <?= $c2Light ?>;
            --c3: <?= $c3Light ?>;
            --c4: <?= $c4Light ?>;
            --c5: <?= $c5Light ?>;
            --c6: <?= $c6Light ?>;
            --c7: <?= $c7Light ?>;
            --glass-bg: <?= $glassBgLight ?>;
            --glass-bg-solid: <?= $glassBgSolidLight ?>;
            --cui-card-bg: <?= $cardBgLight ?>;
            --cui-card-bg-solid: <?= $cardBgSolidLight ?>;
            --cui-sidebar-bg: <?= $sidebarBgLight ?>;
            --cui-header-bg: <?= $headerBgLight ?>;
            --accent-color: <?= $accentColor ?>;
            --cui-primary: <?= $accentColor ?>;
            --cui-primary-rgb: <?= $primaryRgb ?>;
            --cui-body-bg: <?= $bodyBgLight ?>;
        }
        html[data-coreui-theme="dark"] .btn-primary { color: #ffffff !important; }
        /* html[data-coreui-theme="dark"] .badge.bg-primary { color: #ffffff !important; } */
        html[data-coreui-theme="light"] .btn-primary { color: #ffffff !important; }

        <?php if ($mode === 'plain'): ?>
        /* Unified Seamless Look for Plain Theme (Instantly rendered via PHP) */
        body { 
            transition: none !important; 
            background-color: var(--cui-body-bg) !important;
        }
        #scene, .scenery-container { 
            display: none !important; 
        }
        /* html[data-coreui-theme="dark"] .sidebar {
            border-right: none !important;
        } */
        html[data-coreui-theme="dark"] .header {
            border-bottom: none !important;
        }
        html[data-coreui-theme="dark"] .sidebar-nav .nav-link.active {
            background: rgba(255, 255, 255, 0.08) !important;
            color: var(--cui-primary) !important;
            border-radius: 8px;
            margin: 0 8px;
        }
        html[data-coreui-theme="dark"] .sidebar-nav .nav-link.active .nav-icon {
            color: var(--cui-primary) !important;
        }
        <?php else: ?>
        body { background: transparent !important; }
        <?php endif; ?>
    </style>
    <!-- Admin surfaces live in their own file: HTMX head-support reliably
         picks up <link> elements by href, but not edits inside this inline
         <style>, which is what left admin tiles/nav see-through. -->
    <link rel="stylesheet" href="<?= Session::cacheCDN('/assets/css/admin.css') ?>">
    <!-- Profile page surfaces (hero, tabs, medals, charts) -->
    <link rel="stylesheet" href="<?= Session::cacheCDN('/assets/css/profile.css') ?>">
    <?php if (SiteFont::isActive()): ?>
    <!-- Admin-set body font (Admin → Appearance → Site font): real <link> so HTMX head-support carries it across navigations -->
    <link rel="stylesheet" href="<?= Session::cacheCDN('/assets/css/site-font.css') ?>&t=<?= @filemtime(SiteFont::CSS_FILE) ?: time() ?>">
    <?php endif; ?>
</head>

<body class="<?= $isGlassMode ? 'hwa-enabled' : 'hwa-disabled' ?> <?= defined('IS_HOME_PAGE') ? 'lp-home' : '' ?>" data-version="<?= htmlspecialchars(Session::getVersion()) ?>" <?php if (!defined("IS_HOME_PAGE")): ?> hx-boost="true" hx-ext="head-support" hx-target="#main-content" hx-swap="innerHTML show:window:top" hx-indicator="#main-content" <?php endif; ?>>
    <!-- Global HTMX Top Loading Bar -->
    <div id="htmx-top-progress"></div>

    <?php if (!empty($_SESSION['impersonator']['username'])): ?>
    <script>
    /* Delegated so the button can live in the header (or the home chip) —
       the header is rendered later in the document than this script. */
    document.addEventListener('click', async function (e) {
        const btn = e.target && e.target.closest ? e.target.closest('#exit-impersonation') : null;
        if (!btn) return;
        e.preventDefault();
        btn.disabled = true;
        try {
            const res = await fetch('/api/admin/exit_impersonation', {
                method: 'POST',
                headers: { 'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]')?.content || '' }
            });
            const data = await res.json();
            if (data.status === 'success') {
                window.location.href = '/admin/users';
            } else {
                btn.disabled = false;
                if (window.TomNotify) TomNotify.show(data.error || 'Failed to exit', 'Error', 'error', 4000);
            }
        } catch (err) {
            btn.disabled = false;
            if (window.TomNotify) TomNotify.show('Network error', 'Error', 'error', 4000);
        }
    });
    </script>
    <?php endif; ?>


    <div id="scene" style="<?= $mode !== 'plain' ? 'display: block;' : 'display: none;' ?>">
        <?php
        $layerDepths = [0.8, 0.5, 0.3, 0.1, 0.05, 0.04, 0.03, 0.02];
        foreach (array_values($assets) as $layerIndex => $layerSrc):
            $layerDepth = $layerDepths[$layerIndex] ?? 0.02;
        ?>
        <div class="bg-cover bg-img-<?= $layerIndex + 1 ?>" data-depth="<?= $layerDepth ?>" style="background-image: url('<?= htmlspecialchars($layerSrc) ?>'); display: block;"></div>
        <?php endforeach; ?>
    </div>

    <?php if (defined('IS_HOME_PAGE')): ?>
    <div class="lp-shell min-vh-100" id="launchpad">
    <?php else: ?>
    <?php if (!Session::get('show_session_expired', false) && !defined('IS_PUBLIC_PAGE')): Session::getNav(); endif; ?>

    <div class="wrapper d-flex flex-column min-vh-100 bg-transparent" style="<?= Session::get('show_session_expired', false) ? '--cui-sidebar-occupy-start: 0px;' : '' ?>"> 
    <?php if (!Session::get('show_session_expired', false)): ?>
        <?php if (defined('IS_PUBLIC_PAGE')): ?>
            <?php include __DIR__ . '/partials/_public_header.php'; ?>
        <?php else: ?>
            <?php Session::getSiteNav(); ?>
        <?php endif; ?>
    <?php endif; ?>

    <div class="body flex-grow-1 bg-transparent d-flex flex-column <?= Session::get('show_session_expired', false) ? 'align-items-center justify-content-center p-0 m-0' : '' ?>"> 
        <div id="main-content" class="bg-transparent" style="display: contents;">
    <?php endif; ?>
                <?php
                // Build htmx-page-bootstrap JSON for breadcrumb + page metadata
                $pageTitle = Session::$pageTitle ?? 'Dashboard';
                $titleParts = array_map('trim', preg_split('/\s*\|\s*|\s*\/\s*/', $pageTitle));
                $labHash = Session::get('full_instance_hash');
                $challengeHash = Session::get('challenge_instance_hash');
                $breadcrumbs = [];
                $pathSoFar = '';
                $hasLabsContext = false;
                $hasChallengesContext = false;
                $count = count($titleParts);

                foreach ($titleParts as $index => $part) {
                    $lowerPart = strtolower($part);
                    $url = null;

                    if (stripos($lowerPart, 'lab') !== false) $hasLabsContext = true;
                    if (stripos($lowerPart, 'challenge') !== false) $hasChallengesContext = true;

                    $quizParent = Session::get('parent_topic');
                    $quizSubtopic = Session::get('current_subtopic');
                    $quizCategory = Session::get('current_topic');

                    if (strcasecmp($lowerPart, 'quiz') === 0) {
                        $url = '/quiz';
                    } elseif (strcasecmp($lowerPart, 'spot quiz') === 0) {
                        $quiz = Session::get('current_quiz');
                        $url = $quiz ? "/quiz/v/" . $quiz['hash'] : '/quiz';
                    } elseif (($quizParent && strcasecmp($part, trim($quizParent['title'])) === 0) ||
                              ($quizCategory && strcasecmp($part, trim($quizCategory['title'])) === 0)) {
                        $cat = $quizParent ?? $quizCategory;
                        $url = "/quiz/" . ($cat['id'] ?? $cat['_id']);
                    } elseif ($quizSubtopic && strcasecmp($part, trim($quizSubtopic['title'])) === 0) {
                        $catId = $quizParent ? ($quizParent['id'] ?? $quizParent['_id']) : ($quizCategory ? ($quizCategory['id'] ?? $quizCategory['_id']) : 'all');
                        $url = "/quiz/$catId/Recent/" . ($quizSubtopic['id'] ?? $quizSubtopic['_id']);
                    } elseif (stripos($lowerPart, 'home') !== false) {
                        $url = '/';
                    } elseif (stripos($lowerPart, 'dashboard') !== false) {
                        if ($hasLabsContext && $labHash) $url = "/labs/dashboard/$labHash";
                        elseif ($hasChallengesContext && $challengeHash) $url = "/challenges/dashboard/$challengeHash";
                        else $url = '/dashboard';
                    } elseif ($lowerPart === 'lab' || $lowerPart === 'labs') {
                        $url = '/labs';
                    } elseif ($lowerPart === 'challenge' || $lowerPart === 'challenges') {
                        $url = '/challenges';
                    } elseif ($lowerPart === 'service' || $lowerPart === 'services') {
                        $url = '/services';
                    } elseif (stripos($lowerPart, 'mysql server') !== false) { $url = '/services/mysql';
                    } elseif (stripos($lowerPart, 'mariadb server') !== false) { $url = '/services/mariadb';
                    } elseif (stripos($lowerPart, 'postgresql server') !== false) { $url = '/services/postgresql';
                    } elseif (stripos($lowerPart, 'mongodb server') !== false) { $url = '/services/mongodb';
                    } elseif (stripos($lowerPart, 'rabbitmq server') !== false) { $url = '/services/rabbitmq';
                    } elseif (stripos($lowerPart, 'redis server') !== false) { $url = '/services/redis';
                    } elseif (stripos($lowerPart, 'device') !== false) { $url = '/devices';
                    } elseif (stripos($lowerPart, 'network') !== false) { $url = '/network';
                    } elseif (stripos($lowerPart, 'domain') !== false) {
                        if ($hasLabsContext && $labHash) $url = "/labs/domains/$labHash";
                        else $url = '/domains';
                    } elseif (stripos($lowerPart, 'pref') !== false && $hasLabsContext && $labHash) {
                        $url = "/labs/preferences/$labHash";
                    } elseif (stripos($lowerPart, 'account') !== false) { $url = '/account';
                    } elseif (stripos($lowerPart, 'ssl') !== false) { $url = '/ssl';
                    } elseif (stripos($lowerPart, 'achieve') !== false && $challengeHash) {
                        $url = "/challenges/achievements/$challengeHash";
                    } elseif (stripos($lowerPart, 'leader') !== false && $challengeHash) {
                        $url = "/challenges/leaderboard/$challengeHash";
                    } elseif (stripos($lowerPart, 'learn') !== false) {
                        $url = '/learn';
                    } elseif (stripos($lowerPart, 'roadmaps') !== false || stripos($lowerPart, 'roadmap') !== false) {
                        $url = '/roadmaps';
                    }

                    if ($url === null) {
                        $url = ($index === $count - 1) ? ($_SERVER['REQUEST_URI'] ?? '/') : '#';
                    }

                    $breadcrumbs[] = ['name' => $part, 'uri' => $url];
                }

                $pageBootstrap = [
                    'breadcrumbs' => $breadcrumbs,
                    'title' => $pageTitle,
                    'uri' => $_SERVER['REQUEST_URI'] ?? '/',
                    'pageInit' => false,
                ];
                ?>
                <script id="htmx-page-bootstrap" type="application/json"><?= json_encode($pageBootstrap, JSON_UNESCAPED_SLASHES) ?></script>
                <?php
                    if (!Session::get('brokenPage', false)) {
                        echo Session::generatePageBody();
                    } else {
                        echo Session::loadTemplate('_error');
                    }
                    ?>
            <?php if (defined('IS_HOME_PAGE')): ?>
            </div>
            <?php else: ?>
            </div>
        </div>

        <?php if (!Session::get('footer', false) && !Session::get('show_session_expired', false)) { echo Session::generateFooter(); } ?>
    </div>
    <?php endif; ?>
    <!-- Premium Stackable Notification Container -->
    <div id="notification-container" class="toast-container position-fixed top-0 end-0 p-3 notification-container">
        <!-- Toasts will be injected here dynamically -->
    </div>
    <!-- This card section is for the background selection modal -->
    <div class="modal fade" id="bgSelectModal" tabindex="-1" aria-hidden="true">
        <div class="modal-dialog modal-dialog-centered modal-lg">
            <div class="modal-content border-0 rounded-4 shadow-lg deep-blur-modal-content">
                <div class="modal-header border-0 pt-4 px-4 pb-0">
                    <h5 class="fw-bold m-0 text-body-emphasis">Change Background</h5>
                    <button type="button" class="btn-close modal-close-btn" data-coreui-dismiss="modal"></button>
                </div>
                <!-- Dynamic Content Container -->
                <div id="bgSelectModalContent">
                    <div class="p-5 text-center">
                        <i class="bx bx-loader-alt bx-spin text-primary modal-loading-spinner"></i>
                        <div class="mt-3 text-white opacity-75 fw-semibold tracking-widest uppercase modal-loading-text">Loading Backgrounds...</div>
                    </div>
                </div>
                <!-- Ok Button -->
                <div class="modal-footer border-0 px-4 pb-4 pt-0">
                    <button type="button" class="btn btn-primary rounded-pill px-4 fw-semibold" data-coreui-dismiss="modal">Ok</button>
                </div>
            </div>
        </div>
    </div>

    <!-- Plain Theme Color Picker Modal — Edit Custom Theme -->
    <div class="modal fade" id="plainColorModal" tabindex="-1" aria-hidden="true">
        <div class="modal-dialog modal-dialog-centered modal-lg">
            <div class="modal-content border-0 rounded-4 shadow-lg deep-blur-modal-content">
                <div class="modal-header border-0 pt-4 px-4 pb-0">
                    <h5 class="fw-bold m-0 text-body-emphasis">Edit Custom Theme</h5>
                    <button type="button" class="btn-close modal-close-btn" data-coreui-dismiss="modal"></button>
                </div>
                <div class="modal-body p-4" id="plainColorModalContent">
                    <div class="p-5 text-center">
                        <i class="bx bx-loader-alt bx-spin text-primary modal-loading-spinner"></i>
                        <div class="mt-3 text-white opacity-75 fw-semibold tracking-widest uppercase modal-loading-text">Loading Designer...</div>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <!-- Visuals Recommendation Modal (GPU Capability Info) -->
    <div class="modal fade" id="visualsRecommendationModal" tabindex="-1" aria-hidden="true">
        <div class="modal-dialog modal-dialog-centered">
            <div class="modal-content border-0 rounded-4 shadow-lg blur">
                <div class="modal-header border-0 pt-4 px-4 pb-2">
                    <h5 class="fw-bold m-0 text-body-emphasis">Visuals Recommendation</h5>
                    <button type="button" class="btn-close modal-close-btn" data-coreui-dismiss="modal"></button>
                </div>
                <div class="modal-body p-4 pt-2">
                    <p class="small text-body-secondary mb-4">
                        This website use Blur effects for background. This effect is only available if your browser supports WebGL and your GPU is a high performance one. You can check your GPU info below.
                    </p>
                    <div class="rounded-3 overflow-hidden mb-4 gpu-info-table">
                        <table class="table table-borderless mb-0 small">
                            <tbody>
                                <tr>
                                    <td class="py-2 px-3 text-body-secondary">WebGL Support</td>
                                    <td class="py-2 px-3 fw-semibold" id="gpuModalWebGL">Yes</td>
                                </tr>
                                <tr>
                                    <td class="py-2 px-3 text-body-secondary">High Performance GPU</td>
                                    <td class="py-2 px-3 fw-semibold" id="gpuModalHighPerf">Yes</td>
                                </tr>
                                <tr>
                                    <td class="py-2 px-3 text-body-secondary">GPU Vendor</td>
                                    <td class="py-2 px-3 text-body-emphasis" id="gpuModalVendor">-</td>
                                </tr>
                                <tr>
                                    <td class="py-2 px-3 text-body-secondary">Renderer</td>
                                    <td class="py-2 px-3 text-body-emphasis" id="gpuModalRenderer">-</td>
                                </tr>
                            </tbody>
                        </table>
                    </div>
                    <p class="small text-body-secondary mb-4">
                        Note: This info is only for recommendation purpose. You can still use this website without WebGL support or High Performance GPU. However, some visual effects may not work properly.
                    </p>
                    <div class="d-flex justify-content-end">
                        <button type="button" class="btn btn-primary rounded-pill px-4 fw-semibold small" data-coreui-dismiss="modal">Okay</button>
                    </div>
                </div>
                    </div>
        </div>
    </div>

    <?php if (Session::getAuthStatus() === Constants::STATUS_LOGGEDIN): ?>
    <?php include __DIR__ . '/partials/_account_settings_modal.php'; ?>
    <?php endif; ?>

    <script>
    window.TOM_CONFIG = {
        mq_domain: <?= json_encode(get_config('mq_domain') ?: '') ?>,
        mq_ws_port: <?= json_encode((string) (get_config('mq_ws_port') ?? '')) ?>,
        ui_preferences: <?= json_encode($uiPreferences ?? []) ?>
    };
    // Global chat widget context — identity is resolved server-side by the
    // chat API; the client only needs to know whether a session exists.
    window.CHAT_CONTEXT = {
        loggedIn: <?= Session::getAuthStatus() === Constants::STATUS_LOGGEDIN ? 'true' : 'false' ?>,
        callMode: <?= json_encode($chatCallMode) ?>
    };
    </script>
    <script src="<?= Session::cacheCDN('/assets/js/clipboard.js') ?>"></script>
    <script src="<?= Session::cacheCDN('/assets/js/app.js') ?>&t=<?= time() ?>"></script>
    <script src="<?= Session::cacheCDN('/assets/js/chat.js') ?>&t=<?= time() ?>"></script>
    <?php if ($chatCallUiEnabled): ?>
    <!-- Video-call bundle: shipped ONLY when the admin has calls enabled.
         When the mode is "off" this file is never sent — no dead call code. -->
    <script src="<?= Session::cacheCDN('/assets/js/chat-call.js') ?>&t=<?= time() ?>"></script>
    <?php endif; ?>
    <script src="<?= Session::cacheCDN('/assets/js/ui-init.js') ?>"></script>
    <script src="<?= Session::cacheCDN('/assets/js/htmx-bridge.js') ?>"></script>

    <script>
        // Auto-trigger flash toasts from PHP Sessions
        window.onPageLoad(() => {
            <?php 
            $flashTypes = ['success' => 'Success', 'error' => 'Failed', 'info' => 'Notice', 'warning' => 'Warning'];
            foreach ($flashTypes as $key => $title):
                if ($msg = Session::get("toast_$key")): 
            ?>
                if (window.TomNotify) TomNotify.show("<?= htmlspecialchars($msg) ?>", "<?= $title ?>", "<?= $key ?>");
            <?php endif; endforeach; ?>
        });
    </script>

    <?php 
    // This translates your indented Session::$ConsoleLogs into JS
    Console::flush(); 
    ?>
    
    <!-- Masonry Layout Library -->
    <script src="https://cdn.jsdelivr.net/npm/masonry-layout@4/dist/masonry.pkgd.min.js"></script>
    <script src="https://cdn.jsdelivr.net/npm/imagesloaded@5/imagesloaded.pkgd.min.js"></script>

    <!-- Liquid Refraction Filter -->
    <svg style="display:none;" aria-hidden="true">
        <filter id="liquid-refraction">
            <feTurbulence type="fractalNoise" baseFrequency="0.012" numOctaves="3" result="noise" />
            <feDisplacementMap in="SourceGraphic" in2="noise" scale="12" xChannelSelector="R" yChannelSelector="G" />
        </filter>
    </svg>

    <!-- Global Chat Widget (server-rendered DOM; JS wires up listeners only) -->
    <?php include __DIR__ . '/pages/chat.php'; ?>

</body>

</html>