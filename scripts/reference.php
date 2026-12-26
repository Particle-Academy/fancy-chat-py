<?php

// Answers the questions of tests/variants.py with fancy-chat-php. Run by record_reference.py.

declare(strict_types=1);

use FancyChat\Contract\Envelope;
use FancyChat\Contract\Hitl;
use FancyChat\Contract\Machines;
use FancyChat\Contract\Parts;
use FancyChat\Contract\Plan;
use FancyChat\Contract\Projection;
use FancyChat\Contract\Status;
use FancyChat\Contract\Suggestions;

require $argv[1].'/vendor/autoload.php';

// As in Laravel: a warning is an exception.
set_error_handler(fn (int $level, string $text, string $file, int $line) => throw new ErrorException($text, 0, $level, $file, $line));

/** Keys in order, and an empty list and an empty object alike: PHP cannot tell them apart. */
function plain(mixed $value): mixed
{
    if ($value instanceof stdClass) {
        $value = (array) $value;
    }
    if (! is_array($value)) {
        return is_float($value) && floor($value) === $value ? (int) $value : $value;
    }
    if (! array_is_list($value)) {
        ksort($value, SORT_STRING);
    }

    return array_map(plain(...), $value);
}

function fingerprint(mixed $value): string
{
    return substr(hash('sha256', json_encode(plain($value), JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR)), 0, 12);
}

$ask = [
    'event' => fn ($event) => Envelope::validate($event)['error'] ?? null,
    'part' => function ($part, $origin) {
        $error = Parts::validate($part, $origin)['error'] ?? null;

        return $error ?? ['text' => Parts::toText($part)];
    },
    'status' => fn ($snapshot, $config) => fingerprint(Status::derive($snapshot, $config)),
    'move' => function ($machine, $from, $action) {
        $got = Machines::{$machine}($from, $action);

        return $got['ok'] ? [$got['to'], $got['outcome'] ?? null, $got['reason'] ?? null] : null;
    },
    'text' => fn ($part) => Parts::toText($part),
    'decide' => fn ($actor) => Hitl::canDecide($actor),
    'answer' => fn ($question, $draft) => Hitl::canSubmitAnswer($question, $draft)['error'] ?? null,
    'plan' => fn ($prev, $next, $approvals) => Plan::check($prev, $next, $approvals)['error'] ?? null,
    'items' => fn ($items) => Suggestions::checkItems($items)['items'] ?? null,
    'project' => function ($events) {
        $got = Projection::project($events);

        return [$got['state']['lastSeq'], $got['state']['illegal'], fingerprint(['state' => $got['state'], 'rows' => $got['rows']])];
    },
];

$answers = [];
foreach (json_decode(stream_get_contents(STDIN), true, 512, JSON_THROW_ON_ERROR) as $name => $questions) {
    foreach ($questions as $arguments) {
        try {
            $answers[$name][] = $ask[$name](...$arguments);
        } catch (Throwable $error) {
            $answers[$name][] = ['raised' => $error::class];
        }
    }
}
echo json_encode($answers, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR);
