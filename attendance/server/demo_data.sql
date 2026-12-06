-- Small demo data: 5 students, 3 subjects, a weekly timetable (repeats every week).
-- Run it in Neon: Console -> your project -> SQL Editor -> paste -> Run.
-- Run it 0-30 min before the demo: class times are set from the time you run it.
-- Keeps your admins and settings (Telegram, device key, gate times ...). Cambodia time.

ALTER TABLE attendance ADD COLUMN IF NOT EXISTS left_early TEXT;

-- 1) Clear everything except admins and settings
TRUNCATE class_closed, class_cancel, class_attendance, timetable, subject_students, subjects, leaves,
  student_photos, terms, attendance, scans, holidays, students, majors, departments RESTART IDENTITY CASCADE;
UPDATE settings SET value = '' WHERE key IN ('summary_sent_day', 'term_start');

-- 2) Departments and majors
INSERT INTO departments (name, created_at) VALUES ('IT', '2026-01-01T00:00:00'), ('Business', '2026-01-01T00:00:00');
INSERT INTO majors (name, department_id, created_at) VALUES
  ('Software Engineering', 1, '2026-01-01T00:00:00'),
  ('Network Engineering',  1, '2026-01-01T00:00:00'),
  ('Accounting',           2, '2026-01-01T00:00:00');

-- 3) Five students. Sokha has your real card 31C1BA75.
--    To use other real cards: tap them (Unknown card), then register them on the Students page.
INSERT INTO students (uid, student_code, name, major, year, chat_id, created_at) VALUES
  ('31C1BA75', 'SE24001', 'សុខា Sokha',   'Software Engineering', 2, NULL, '2026-01-01T00:00:00'),
  ('A1B2C3D4', 'SE24002', 'ពិសិដ្ឋ Piseth', 'Software Engineering', 2, NULL, '2026-01-01T00:00:00'),
  ('B2C3D4E5', 'NE24001', 'ដារា Dara',     'Network Engineering',  2, NULL, '2026-01-01T00:00:00'),
  ('C3D4E5F6', 'NE24002', 'វណ្ណា Vanna',   'Network Engineering',  2, NULL, '2026-01-01T00:00:00'),
  ('D4E5F6A7', 'AC25001', 'សុភា Sophea',   'Accounting',           1, NULL, '2026-01-01T00:00:00');

-- 4) Subjects
INSERT INTO subjects (code, name, lecturer, year, department_id, majors, created_at) VALUES
  ('SE202', 'Web Programming',       'Ms. Sophy', 2, NULL, 'Software Engineering', '2026-01-01T00:00:00'),
  ('SE205', 'Mobile App',            'Ms. Sophy', 2, NULL, 'Software Engineering', '2026-01-01T00:00:00'),
  ('NE203', 'Routing and Switching', 'Mr. Rith',  2, NULL, 'Network Engineering',  '2026-01-01T00:00:00');

-- 5) Weekly timetable: every class repeats every week on the same day.
--    5a) Normal week (Mon-Sat), on every weekday EXCEPT today's.
INSERT INTO timetable (subject_id, weekday, start_time, end_time, room, created_at)
SELECT s.id, v.wd, v.st, v.en, v.room, to_char(now() AT TIME ZONE 'Asia/Phnom_Penh', 'YYYY-MM-DD"T"HH24:MI:SS')
FROM (VALUES ('SE202', 0, '07:30', '09:00', 'LAB1'), ('SE202', 2, '07:30', '09:00', 'LAB1'),
             ('SE205', 1, '09:15', '10:45', 'R202'), ('SE205', 3, '09:15', '10:45', 'R202'),
             ('SE202', 4, '13:00', '14:30', 'LAB1'),
             ('NE203', 0, '09:15', '10:45', 'R301'), ('NE203', 2, '13:00', '14:30', 'R301'),
             ('NE203', 4, '07:30', '09:00', 'R301'), ('NE203', 5, '07:30', '09:00', 'R301'))
       AS v(code, wd, st, en, room)   -- weekday: 0 = Monday ... 6 = Sunday
JOIN subjects s ON s.code = v.code
WHERE v.wd <> extract(isodow FROM now() AT TIME ZONE 'Asia/Phnom_Penh')::int - 1;

--    5b) TODAY's weekday: times set from now, so the demo works at any hour.
--        These also repeat every week on this weekday.
--    Software Engineering: SE202 in LAB1  starts in 10 min (gate tap now = OK, classroom tap now = on time)
--                          SE205 in R202  until 2 hours from now (check-out before that = Left early)
--    Network Engineering:  NE203 in R301  started 1 hour ago (gate tap now = LATE), ends in 30 min
--    Accounting (Sophea):  no class -> gate uses the fixed 'Late after' (07:30)
INSERT INTO timetable (subject_id, weekday, start_time, end_time, room, created_at)
SELECT s.id, extract(isodow FROM n)::int - 1,
       to_char(n + v.s * interval '1 minute', 'HH24:MI'), to_char(n + v.e * interval '1 minute', 'HH24:MI'),
       v.room, to_char(n - interval '1 day', 'YYYY-MM-DD"T"HH24:MI:SS')
FROM (VALUES ('SE202', 10, 55, 'LAB1'), ('SE205', 60, 120, 'R202'), ('NE203', -60, 30, 'R301'))
       AS v(code, s, e, room)
JOIN subjects s ON s.code = v.code
CROSS JOIN (SELECT now() AT TIME ZONE 'Asia/Phnom_Penh' AS n) t;

-- 6) A little history: yesterday at the gate (Piseth late, Vanna absent, Dara left early)
INSERT INTO attendance (student_id, day, check_in, check_out, status, left_early)
SELECT st.id, to_char((now() AT TIME ZONE 'Asia/Phnom_Penh')::date - 1, 'YYYY-MM-DD'), v.cin, v.cout, v.status, v.early
FROM (VALUES ('SE24001', '07:05:00', '16:35:00', 'Present', NULL),
             ('SE24002', '07:48:00', '16:32:00', 'Late',    NULL),
             ('NE24001', '07:10:00', '13:15:00', 'Present', '15:30'),
             ('AC25001', '07:20:00', '11:30:00', 'Present', NULL)) AS v(code, cin, cout, status, early)
JOIN students st ON st.student_code = v.code;

-- Check: 5 students, 3 subjects, 10-12 classes a week, 4 gate records yesterday, and today's classes
SELECT (SELECT COUNT(*) FROM students) AS students, (SELECT COUNT(*) FROM subjects) AS subjects,
       (SELECT COUNT(*) FROM timetable) AS classes_a_week, (SELECT COUNT(*) FROM attendance) AS gate_records,
       (SELECT string_agg(s.code || ' ' || t.start_time || '-' || t.end_time || ' ' || t.room, ', ' ORDER BY t.start_time)
          FROM timetable t JOIN subjects s ON s.id = t.subject_id
         WHERE t.weekday = extract(isodow FROM now() AT TIME ZONE 'Asia/Phnom_Penh')::int - 1) AS today;
