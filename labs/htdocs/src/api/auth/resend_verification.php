<?php
/**
 * API endpoint: auth/resend_verification
 * Called via: /api/auth/resend_verification → api.php?request=resend_verification&namespace=auth
 *
 * This file defines a function named after the endpoint. The REST front controller
 * includes this file and calls the function dynamically.
 */

require_once __DIR__ . '/../../../src/load.php';

function resend_verification() {
    global $api;

    if (!$api->paramsExists(['email'])) {
        $api->response($api->json(['status' => 'error', 'error' => 'Invalid email address.']), 400);
    }

    $email = trim((string)($api->_request['email'] ?? ''));
    if ($email === '' || !filter_var($email, FILTER_VALIDATE_EMAIL)) {
        $api->response($api->json(['status' => 'error', 'error' => 'Invalid email address.']), 400);
    }

    $db = DatabaseConnection::getDefaultDatabase();
    $user = $db->users->findOne(
        ['email' => $email],
        ['email' => 1, 'username' => 1, 'is_verified' => 1, 'password' => 1, 'auth_provider' => 1]
    );

    if ($user && empty($user['is_verified']) && !empty($user['password'])) {
        $token = bin2hex(random_bytes(32));
        $db->users->updateOne(
            ['_id' => $user['_id']],
            ['$set' => ['verification_token' => $token]]
        );
        \Auth\Mailer::sendVerification($email, $user['username'] ?? $email, $token);
    }

    // Always respond generically — never reveal whether an email exists or is verified.
    $api->response($api->json(['status' => 'success', 'message' => 'If an unverified account exists for this email, a verification link has been sent.']), 200);
}
