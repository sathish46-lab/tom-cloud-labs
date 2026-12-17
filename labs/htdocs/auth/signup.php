<?php
require_once '../src/load.php';

// Force full page reload if accessed via HTMX
if (isset($_SERVER['HTTP_HX_REQUEST']) && $_SERVER['HTTP_HX_REQUEST'] == 'true') {
    header('HX-Redirect: /signup');
    exit;
}

header('Cache-Control: no-store, no-cache, must-revalidate, max-age=0');

use Auth\GoogleAuth;
use Auth\Mailer;
use MongoDB\BSON\Regex;

// 1. Initialize Google Auth (metadata cached; page still works if Google is down)
$google     = new GoogleAuth();
$metadata   = cached_google_metadata();
$google_url = $metadata ? $google->getAuthUrl($metadata) : null;

$error   = null;
$success = null;

if ($_SERVER['REQUEST_METHOD'] === 'POST' && isset($_POST['email'], $_POST['password'])) {

    if (!Session::validateCsrf(post_str('_csrf_token', 256) ?? '')) {
        http_response_code(403);
        $error = 'Invalid security token. Please try again.';
    } else {
        // Strings only (arrays / operator payloads become null -> validation error)
        $email      = strtolower(trim(post_str('email', 254) ?? ''));
        $username   = trim(post_str('username', 20) ?? '');
        $first_name = trim(post_str('first_name', 50) ?? '');
        $last_name  = trim(post_str('last_name', 50) ?? '');
        $password   = post_str('password', 1024) ?? '';

        // ---- Validate everything BEFORE touching the database ----
        if ($first_name === '') {
            $error = 'First name is required (max 50 characters).';
        } elseif (!filter_var($email, FILTER_VALIDATE_EMAIL)) {
            $error = 'Please enter a valid email address.';
        } elseif (!preg_match('/^[a-zA-Z0-9_]{3,20}$/D', $username)) {
            $error = 'Username must be 3-20 characters and contain only letters, numbers, and underscores.';
        } elseif (ctype_digit($username)) {
            $error = 'Username must contain at least one letter.';
        } elseif (($pwError = validate_password_strength($password)) !== null) {
            $error = $pwError;
        }

        if ($error) {
            http_response_code(422);
        } else {
            try {
                $db = DatabaseConnection::getDefaultDatabase();

                // Regex takes pattern and flags SEPARATELY (no /.../ delimiters).
                $exists = $db->users->findOne(
                    ['$or' => [
                        ['email' => $email],
                        ['username' => new Regex('^' . preg_quote($username, '/') . '$', 'i')],
                    ]],
                    ['projection' => ['_id' => 1]]
                );

                if ($exists) {
                    http_response_code(409);
                    $error = 'Username or Email already exists.';
                } else {
                    $token = bin2hex(random_bytes(32));

                    try {
                        $db->users->insertOne([
                            'user_id'            => DatabaseConnection::getNextSequence('userid'),
                            'username'           => $username,
                            'email'              => $email,
                            'first_name'         => $first_name,
                            'last_name'          => $last_name,
                            'password'           => password_hash($password, PASSWORD_DEFAULT),
                            'verification_token' => $token,
                            'is_verified'        => false,
                            'state'              => 'pending',
                            'created_at'         => time(),
                            ...get_client_ip_fields(),
                            'theme_preferences'  => [
                                'mode'          => 'spiderman',
                                'plain_color'   => '#010d12',
                                'accent_color'  => '#8b91f9',
                                'custom_slots'  => [],
                                'custom_themes' => [],
                            ],
                        ]);
                    } catch (\MongoDB\Driver\Exception\BulkWriteException $e) {
                        // 11000 = duplicate key: lost a race, the unique index caught it.
                        if ($e->getCode() === 11000 || str_contains($e->getMessage(), 'E11000')) {
                            http_response_code(409);
                            $error = 'Username or Email already exists.';
                        } else {
                            throw $e;
                        }
                    }

                    if (!$error) {
                        try {
                            if (Mailer::sendVerification($email, $username, $token)) {
                                $success = 'Registration successful! Please check your email.';
                            } else {
                                $error = 'Account created but verification email failed. Please contact support.';
                            }
                        } catch (\Throwable $e) {
                            error_log('Signup mail error: ' . $e->getMessage());
                            $error = 'Account created but verification email failed. Please contact support.';
                        }
                    }
                }
            } catch (\MongoDB\Driver\Exception\Exception $e) {
                error_log('Signup DB error: ' . $e->getMessage());
                http_response_code(503);
                $error = 'Service temporarily unavailable. Please try again shortly.';
            } catch (\Throwable $e) {
                error_log('Signup error: ' . get_class($e) . ': ' . $e->getMessage());
                http_response_code(500);
                $error = 'Something went wrong. Please try again.';
            }
        }
    }
}

define('IS_LOGIN_PAGE', true);
Session::$pageTitle = 'Register';
Session::set('seo_description', 'Create a free ' . Session::siteName() . ' account to start deploying your own automated lab environments today.');
Session::set('seo_keywords', 'Register, Sign Up, ' . Session::siteName() . ', Create Account');
// Admin SEO defaults (Appearance → SEO) win over the page copy when customized
require_once __DIR__ . '/../src/lib/core/SiteSeo.class.php';
$seoCustom = SiteSeo::stored();
if ($seoCustom['description'] !== '') Session::set('seo_description', SiteSeo::description());
if ($seoCustom['keywords'] !== '')    Session::set('seo_keywords', SiteSeo::keywords());
?>
<!DOCTYPE html>
<html lang="en" data-coreui-theme="dark">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, shrink-to-fit=no">
    <meta name="description" content="<?= htmlspecialchars((string)Session::get('seo_description')) ?>">
    <meta name="keywords" content="<?= htmlspecialchars((string)Session::get('seo_keywords')) ?>">
    <meta name="author" content="<?= htmlspecialchars(SiteSeo::author()) ?>">
    <title><?= htmlspecialchars(Session::$pageTitle) ?></title>
    <link rel="icon" type="image/png" href="<?= htmlspecialchars(Session::favicon()) ?>">

    <!-- CoreUI & Bootstrap -->
    <link href="https://cdn.jsdelivr.net/npm/@coreui/coreui@5.0.2/dist/css/coreui.min.css" rel="stylesheet">

    <!-- Fonts and Icons -->
    <link href="https://fonts.googleapis.com/css2?family=Ubuntu:wght@300;400;500;700&display=swap" rel="stylesheet">
    <link href='https://cdn.jsdelivr.net/npm/boxicons@2.1.4/css/boxicons.min.css' rel='stylesheet'>

    <style>
        body {
            margin: 0; padding: 0;
            background-color: #0f172a;
            color: white;
            font-family: 'Ubuntu', sans-serif;
            overflow-x: hidden;
            background-image: radial-gradient(circle at top right, rgba(56, 189, 248, 0.15), transparent 500px),
                              radial-gradient(circle at bottom left, rgba(251, 146, 60, 0.15), transparent 500px);
        }
        a { text-decoration: none; }
    </style>
</head>
<body>

<div class="min-vh-100 d-flex align-items-center">
    <div class="container">
        <div class="row justify-content-center align-items-center">

            <div class="col-lg-5 d-none d-lg-block pe-lg-5 text-white" style="text-shadow: 0 2px 10px rgba(0,0,0,0.5);">
                <img src="<?= htmlspecialchars(Session::logo()) ?>" width="60" class="mb-3" alt="Logo" style="filter: drop-shadow(0 0 10px rgba(56,189,248,0.5));">
                <h1 id="animated-heading" class="display-4 fw-bolder mb-3" style="line-height: 1.1; letter-spacing: -1px; transition: opacity 0.5s ease-in-out;">
                    Join the <span style="color: #fb923c;">Hub.</span><br>
                    Ignite <span style="color: #38bdf8;">Innovation.</span>
                </h1>

                <div class="p-3 rounded-4" style="background: rgba(0, 0, 0, 0.4); border: 1px solid rgba(255, 255, 255, 0.1); backdrop-filter: blur(10px); box-shadow: 0 10px 30px rgba(0,0,0,0.2);">
                    <i class='bx bxs-quote-alt-left fs-2 mb-2 opacity-75' style="color: #fb923c;"></i>
                    <p class="fs-6 fst-italic text-white mb-3" style="line-height: 1.5; text-shadow: 0 1px 2px rgba(0,0,0,0.8);">
                        "The learning environment provided here is unparalleled. It empowers true engineers to securely test, break, and build the systems of tomorrow."
                    </p>
                    <a href="#" onclick="event.preventDefault(); window.open('https://sathish46.in', '_blank'); setTimeout(() => { window.open('https://tomweb.in', '_blank'); }, 800);" class="d-flex align-items-center gap-3 text-decoration-none text-light" style="transition: opacity 0.2s;" onmouseover="this.style.opacity='0.8'" onmouseout="this.style.opacity='1'">
                        <img src="<?= htmlspecialchars(Session::cdn3('author/sathish.png')) ?>" width="40" height="40" class="rounded-circle border border-2" style="border-color: #9ca3af; object-fit: cover;" alt="Avatar">
                        <div>
                            <div class="fw-bold fs-6 text-white" style="text-shadow: 0 1px 2px rgba(0,0,0,0.8);">Sathish46 🔥</div>
                            <div class="small" style="color: rgba(255, 255, 255, 0.9); text-shadow: 0 1px 2px rgba(0,0,0,0.8);">CEO & Founder, <?= htmlspecialchars(Session::siteName()) ?> 😎</div>
                        </div>
                    </a>
                </div>
            </div>

            <script>
                document.addEventListener("DOMContentLoaded", function() {
                    const headings = [
                        { line1: 'Join the <span style="color: #fb923c;">Hub.</span>', line2: 'Ignite <span style="color: #38bdf8;">Innovation.</span>' },
                        { line1: 'Empower <span style="color: #fb923c;">Engineers.</span>', line2: 'Build the <span style="color: #38bdf8;">Future.</span>' },
                        { line1: 'Master <span style="color: #fb923c;">DevOps.</span>', line2: 'Deploy <span style="color: #38bdf8;">Securely.</span>' }
                    ];
                    let currentIndex = 0;
                    const headingBlock = document.getElementById("animated-heading");

                    setInterval(() => {
                        headingBlock.style.opacity = 0;
                        setTimeout(() => {
                            currentIndex = (currentIndex + 1) % headings.length;
                            headingBlock.innerHTML = headings[currentIndex].line1 + '<br>' + headings[currentIndex].line2;
                            headingBlock.style.opacity = 1;
                        }, 500);
                    }, 3000);
                });
            </script>

            <div class="col-md-8 col-lg-4">
                <div class="card shadow-lg border-0 rounded-4 p-3">
                    <div class="card-body">
                        <h4 class="fw-bold mb-3 text-body">Create account</h4>

                        <?php if ($error): ?>
                            <div class="alert alert-danger d-flex align-items-center p-2 border-0 small mb-3"
                                 style="background-color: rgba(248,81,73,0.1); color: #ff7b72;">
                                <i class="bx bx-error-circle me-2 fs-5"></i>
                                <div><?= htmlspecialchars($error) ?></div>
                            </div>
                        <?php endif; ?>

                        <?php if ($success): ?>
                            <div class="text-center py-3">
                                <div class="avatar avatar-xl bg-success-subtle text-success mb-2">
                                    <i class="bx bx-envelope fs-1"></i>
                                </div>
                                <h5 class="fw-bold text-success"><?= htmlspecialchars($success) ?></h5>
                                <p class="small text-secondary px-3">We have sent a link to your email to verify your account.</p>
                                <a href="/signin" class="btn btn-warning rounded-pill px-4 mt-2">Back to Sign In</a>
                            </div>
                        <?php else: ?>
                            <form method="POST">
                                <?= Session::csrfField() ?>
                                <div class="row g-2 mb-2">
                                    <div class="col-6">
                                        <label class="small fw-bold text-secondary mb-1">FIRST NAME</label>
                                        <div class="input-group">
                                            <input type="text" name="first_name" maxlength="50" autocomplete="given-name" class="form-control" placeholder="Tom" required>
                                        </div>
                                    </div>
                                    <div class="col-6">
                                        <label class="small fw-bold text-secondary mb-1">LAST NAME</label>
                                        <div class="input-group">
                                            <input type="text" name="last_name" maxlength="50" autocomplete="family-name" class="form-control" placeholder="Lab">
                                        </div>
                                    </div>
                                </div>

                                <div class="mb-2">
                                    <label class="small fw-bold text-secondary mb-1">USERNAME</label>
                                    <div class="input-group">
                                        <span class="input-group-text bg-transparent border-end-0">
                                            <i class="bx bx-user"></i>
                                        </span>
                                        <input type="text" name="username" minlength="3" maxlength="20" pattern="[A-Za-z0-9_]{3,20}" autocomplete="username" class="form-control border-start-0 ps-0" placeholder="TomLab" required>
                                    </div>
                                </div>

                                <div class="mb-2">
                                    <label class="small fw-bold text-secondary mb-1">EMAIL ADDRESS</label>
                                    <div class="input-group">
                                        <span class="input-group-text bg-transparent border-end-0">
                                            <i class="bx bx-envelope"></i>
                                        </span>
                                        <input type="email" name="email" maxlength="254" autocomplete="email" class="form-control border-start-0 ps-0" required>
                                    </div>
                                </div>

                                <div class="mb-3">
                                    <label class="small fw-bold text-secondary mb-1">PASSWORD</label>
                                    <div class="input-group">
                                        <span class="input-group-text bg-transparent border-end-0">
                                            <i class="bx bx-lock-alt"></i>
                                        </span>
                                        <input type="password" name="password" id="signup-password" minlength="8" maxlength="72" autocomplete="new-password" class="form-control border-start-0 border-end-0 ps-0" required>
                                        <button class="input-group-text bg-transparent border-start-0" type="button" onclick="togglePassword('signup-password', this)" style="cursor: pointer;" aria-label="Show or hide password">
                                            <i class="bx bx-hide"></i>
                                        </button>
                                    </div>
                                    <div class="mt-1 text-secondary" style="font-size: 0.65rem;">
                                        Use 8-72 characters with a mix of letters and numbers.
                                    </div>
                                </div>

                                <button type="submit" class="btn btn-warning btn-lg w-100 mb-2 fw-bold">
                                    Create account
                                </button>
                            </form>

                            <?php if ($google_url): ?>
                            <div class="d-flex align-items-center my-2">
                                <hr class="flex-grow-1 opacity-25">
                                <span class="mx-2 small text-secondary">or sign up with</span>
                                <hr class="flex-grow-1 opacity-25">
                            </div>

                            <a href="<?= htmlspecialchars($google_url) ?>"
                               class="btn btn-outline-secondary btn-lg w-100 d-flex align-items-center justify-content-center fw-semibold">
                                <img src="https://www.gstatic.com/images/branding/product/1x/gsa_512dp.png" width="18" class="me-2" alt="Google Logo">
                                Google
                            </a>
                            <?php endif; ?>
                        <?php endif; ?>

                        <p class="text-center mt-3 mb-0 small text-secondary">
                            Already have an account?
                            <a href="/signin" class="text-warning fw-bold text-decoration-none">
                                Sign in
                            </a>
                        </p>
                    </div>
                </div>
            </div>
        </div>
    </div>
</div>

<script>
function togglePassword(inputId, btn) {
    const input = document.getElementById(inputId);
    const icon = btn.querySelector('i');
    if (input.type === 'password') {
        input.type = 'text';
        icon.classList.replace('bx-hide', 'bx-show');
    } else {
        input.type = 'password';
        icon.classList.replace('bx-show', 'bx-hide');
    }
}
</script>
</body>
</html>