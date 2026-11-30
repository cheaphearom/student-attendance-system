-- Reset all attendance data and load test data (gate + class attendance).
-- Run it in Neon: Console -> your project -> SQL Editor -> paste -> Run.
-- Keeps your admins and settings (Telegram, device key ...). Times are Cambodia time.

-- 1) Clear everything except admins and settings
TRUNCATE class_closed, class_attendance, timetable, subjects, attendance, scans, holidays, students
  RESTART IDENTITY CASCADE;
UPDATE settings SET value = '' WHERE key IN ('summary_sent_day', 'term_start');

-- 2) Students: Computer Science Year 2 (6) and Business Year 1 (4)
--    Put your own Telegram chat ID on Sokha later (Students -> Edit) to see student messages.
INSERT INTO students (uid, student_code, name, major, year, chat_id, created_at) VALUES
  ('31C1BA75', 'CS24001', 'សុខា Sokha',        'Computer Science', 2, NULL, '2026-01-01T00:00:00'),
  ('A1B2C3D4', 'CS24002', 'ពិសិដ្ឋ Piseth',     'Computer Science', 2, NULL, '2026-01-01T00:00:00'),
  ('B2C3D4E5', 'CS24003', 'ស្រីនាង Sreyneang', 'Computer Science', 2, NULL, '2026-01-01T00:00:00'),
  ('C3D4E5F6', 'CS24004', 'ដារា Dara',          'Computer Science', 2, NULL, '2026-01-01T00:00:00'),
  ('D4E5F6A7', 'CS24005', 'វណ្ណា Vanna',        'Computer Science', 2, NULL, '2026-01-01T00:00:00'),
  ('E5F6A7B8', 'CS24006', 'បូរ៉ា Bora',          'Computer Science', 2, NULL, '2026-01-01T00:00:00'),
  ('F6A7B8C9', 'BA25001', 'សុភា Sophea',        'Business',         1, NULL, '2026-01-01T00:00:00'),
  ('A7B8C9D0', 'BA25002', 'រតនា Ratana',        'Business',         1, NULL, '2026-01-01T00:00:00'),
  ('B8C9D0E1', 'BA25003', 'មករា Makara',        'Business',         1, NULL, '2026-01-01T00:00:00'),
  ('C9D0E1F2', 'BA25004', 'ចាន់ធី Chanthy',     'Business',         1, NULL, '2026-01-01T00:00:00');

-- 3) Subjects (no lecturer chat ID -> class summaries go to your main group/channel)
INSERT INTO subjects (code, name, lecturer, lecturer_chat_id, major, year, created_at) VALUES
  ('CS201', 'Database Systems',        'Mr. Dara',  NULL, 'Computer Science', 2, '2026-01-01T00:00:00'),
  ('CS202', 'Web Programming',         'Ms. Sophy', NULL, 'Computer Science', 2, '2026-01-01T00:00:00'),
  ('BA101', 'Principles of Marketing', 'Mr. Vibol', NULL, 'Business',         1, '2026-01-01T00:00:00');

-- 4) Timetable: the same classes every day of the week, so you can test on any day.
--    created_at = now, so classes that already started today don't send a summary.
INSERT INTO timetable (subject_id, weekday, start_time, end_time, room, created_at)
SELECT s.id, d, v.start_time, v.end_time, v.room,
       to_char(now() AT TIME ZONE 'Asia/Phnom_Penh', 'YYYY-MM-DD"T"HH24:MI:SS')
FROM (VALUES ('CS201', '07:30', '09:00', 'R201'),
             ('BA101', '08:00', '09:30', 'R105'),
             ('CS202', '09:15', '10:45', 'R201'),
             ('CS201', '14:00', '15:30', 'R201'),
             ('BA101', '14:00', '15:30', 'R105')) AS v(code, start_time, end_time, room)
JOIN subjects s ON s.code = v.code
CROSS JOIN generate_series(0, 6) AS d;

-- 5) A class that is on RIGHT NOW in room LAB1 (started 5 min ago, ends in 40 min),
--    so you can test a classroom reader immediately. Tap within 5 min = on time, later = late.
--    When it ends, the class summary image goes to Telegram.
INSERT INTO timetable (subject_id, weekday, start_time, end_time, room, created_at)
SELECT s.id,
       extract(isodow FROM now() AT TIME ZONE 'Asia/Phnom_Penh')::int - 1,
       to_char(now() AT TIME ZONE 'Asia/Phnom_Penh' - interval '5 minutes', 'HH24:MI'),
       to_char(now() AT TIME ZONE 'Asia/Phnom_Penh' + interval '40 minutes', 'HH24:MI'),
       'LAB1',
       to_char(now() AT TIME ZONE 'Asia/Phnom_Penh' - interval '1 day', 'YYYY-MM-DD"T"HH24:MI:SS')
FROM subjects s WHERE s.code = 'CS202';

-- 6) Gate history for the last 6 days (History page, trend chart, student calendar).
--    Bora is always late; Piseth and Makara miss every second day.
INSERT INTO attendance (student_id, day, check_in, check_out, status)
SELECT st.id, to_char((now() AT TIME ZONE 'Asia/Phnom_Penh')::date - n, 'YYYY-MM-DD'),
       CASE WHEN st.student_code = 'CS24006' THEN '07:4' || (n % 10) || ':00'
            ELSE '07:0' || ((st.id + n) % 10) || ':00' END,
       '16:3' || (n % 10) || ':00',
       CASE WHEN st.student_code = 'CS24006' THEN 'Late' ELSE 'Present' END
FROM students st CROSS JOIN generate_series(1, 6) AS n
WHERE NOT (st.student_code IN ('CS24002', 'BA25003') AND n % 2 = 0);

-- 7) Class history for the last 6 days (morning CS201 and BA101).
--    Piseth and Makara: 3 of 6 = 50% -> shown under "Below 80%". Bora: late but attended.
INSERT INTO class_attendance (timetable_id, student_id, day, time, status)
SELECT t.id, st.id, to_char(dy.d, 'YYYY-MM-DD'),
       CASE WHEN x.status = 'Absent' THEN NULL
            WHEN x.status = 'Late' THEN to_char(t.start_time::time + interval '18 minutes', 'HH24:MI:SS')
            ELSE to_char(t.start_time::time - interval '5 minutes', 'HH24:MI:SS') END,
       x.status
FROM (SELECT n, (now() AT TIME ZONE 'Asia/Phnom_Penh')::date - n AS d FROM generate_series(1, 6) AS n) dy
JOIN timetable t ON t.weekday = extract(isodow FROM dy.d)::int - 1
                AND t.room <> 'LAB1' AND t.start_time IN ('07:30', '08:00')
JOIN subjects sj ON sj.id = t.subject_id
JOIN students st ON st.major = sj.major AND st.year = sj.year
CROSS JOIN LATERAL (SELECT CASE
    WHEN st.student_code IN ('CS24002', 'BA25003') AND dy.n % 2 = 0 THEN 'Absent'
    WHEN st.student_code = 'CS24006' THEN 'Late'
    ELSE 'Present' END AS status) x;

INSERT INTO class_closed (timetable_id, day, closed_at)
SELECT DISTINCT timetable_id, day, day || 'T23:00:00' FROM class_attendance;

-- Check: should show 10 students, 3 subjects, 36 classes a week
SELECT (SELECT COUNT(*) FROM students) AS students,
       (SELECT COUNT(*) FROM subjects) AS subjects,
       (SELECT COUNT(*) FROM timetable) AS classes_a_week,
       (SELECT COUNT(*) FROM class_attendance) AS class_records;
