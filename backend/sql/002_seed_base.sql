-- Default lab configuration (singleton row id = 1)
INSERT INTO lab_settings (id)
VALUES (1)
ON CONFLICT (id) DO NOTHING;

-- Five permanent rotation cycles (special holidays are added dynamically)
INSERT INTO rotation_cycles (cycle_type, name) VALUES
    ('NOON',              'Mon-Sat Noon Couple Cycle'),
    ('NIGHT_REPLACEMENT', 'Morning-to-Night Replacement Cycle'),
    ('SUNDAY_MORNING',    'Sunday Morning Cycle'),
    ('SUNDAY_NOON',       'Sunday Noon Cycle'),
    ('NORMAL_HOLIDAY',    'Shared Normal Holidays Cycle')
ON CONFLICT DO NOTHING;