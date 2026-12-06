-- Reset all attendance data and load test data (gate + class attendance).
-- Run it in Neon: Console -> your project -> SQL Editor -> paste -> Run.
-- Keeps your admins and settings (Telegram, device key ...). Times are Cambodia time.

-- 0) New column for "Left early" check-outs (the app also adds it by itself)
ALTER TABLE attendance ADD COLUMN IF NOT EXISTS left_early TEXT;

-- 1) Clear everything except admins and settings
TRUNCATE class_closed, class_cancel, class_attendance, timetable, subject_students, subjects, leaves,
  student_photos, terms, attendance, scans, holidays, students, majors, departments RESTART IDENTITY CASCADE;
UPDATE settings SET value = '' WHERE key IN ('summary_sent_day', 'term_start');

-- 2) Departments and their majors
INSERT INTO departments (name, chat_id, created_at) VALUES
  ('IT',       NULL, '2026-01-01T00:00:00'),
  ('Business', NULL, '2026-01-01T00:00:00');
INSERT INTO majors (name, department_id, created_at) VALUES
  ('Software Engineering',   1, '2026-01-01T00:00:00'),
  ('Network Engineering',    1, '2026-01-01T00:00:00'),
  ('Information Technology', 1, '2026-01-01T00:00:00'),
  ('Accounting',             2, '2026-01-01T00:00:00'),
  ('Marketing',              2, '2026-01-01T00:00:00');

-- 3) Students: IT Year 2 (SE 3, NE 2, IT 1) and Business Year 1 (4)
--    Put your own Telegram chat ID on Sokha later (Students -> Edit) to see student messages.
INSERT INTO students (uid, student_code, name, major, year, chat_id, created_at) VALUES
  ('31C1BA75', 'SE24001', 'សុខា Sokha',        'Software Engineering',   2, NULL, '2026-01-01T00:00:00'),
  ('A1B2C3D4', 'SE24002', 'ពិសិដ្ឋ Piseth',     'Software Engineering',   2, NULL, '2026-01-01T00:00:00'),
  ('B2C3D4E5', 'SE24003', 'ស្រីនាង Sreyneang', 'Software Engineering',   2, NULL, '2026-01-01T00:00:00'),
  ('C3D4E5F6', 'NE24001', 'ដារា Dara',          'Network Engineering',    2, NULL, '2026-01-01T00:00:00'),
  ('D4E5F6A7', 'NE24002', 'វណ្ណា Vanna',        'Network Engineering',    2, NULL, '2026-01-01T00:00:00'),
  ('E5F6A7B8', 'IT24001', 'បូរ៉ា Bora',          'Information Technology', 2, NULL, '2026-01-01T00:00:00'),
  ('F6A7B8C9', 'AC25001', 'សុភា Sophea',        'Accounting',             1, NULL, '2026-01-01T00:00:00'),
  ('A7B8C9D0', 'AC25002', 'រតនា Ratana',        'Accounting',             1, NULL, '2026-01-01T00:00:00'),
  ('B8C9D0E1', 'MK25001', 'មករា Makara',        'Marketing',              1, NULL, '2026-01-01T00:00:00'),
  ('C9D0E1F2', 'MK25002', 'ចាន់ធី Chanthy',     'Marketing',              1, NULL, '2026-01-01T00:00:00');

-- 4) Subjects: for a whole department, or for chosen majors ('A|B'), plus a year.
--    No chat IDs -> summaries go to your main group/channel.
INSERT INTO subjects (code, name, lecturer, lecturer_chat_id, year, department_id, majors, created_at) VALUES
  ('IT201', 'Database Systems',        'Mr. Dara',  NULL, 2, 1,    NULL,                                          '2026-01-01T00:00:00'),
  ('SE202', 'Web Programming',         'Ms. Sophy', NULL, 2, NULL, 'Software Engineering|Information Technology', '2026-01-01T00:00:00'),
  ('NE203', 'Routing and Switching',   'Mr. Rith',  NULL, 2, NULL, 'Network Engineering',                         '2026-01-01T00:00:00'),
  ('BA101', 'Principles of Marketing', 'Mr. Vibol', NULL, 1, 2,    NULL,                                          '2026-01-01T00:00:00');

-- 4b) A lecturer login for IT201:  username  dara   password  lecturer123
--     (change the password in My account, or delete the account in Settings, before real use)
INSERT INTO admins (username, password_hash, created_at, role, full_name)
VALUES ('dara', 'scrypt:32768:8:1$DCXq4xxA53KxzujS$958faffe16104c6a1f851fb9d79d39e843da6964a2a3d81e95621686a81a9d8ff2ccc3063f6a5137364d34ad6b955d024028305082fe1565db3a5452b2de6ee3', '2026-01-01T00:00:00', 'lecturer', 'Mr. Dara')
ON CONFLICT (username) DO NOTHING;
UPDATE subjects SET lecturer_id = (SELECT id FROM admins WHERE username = 'dara') WHERE code = 'IT201';

-- 4c) The current term: from 60 days ago to 90 days ahead
INSERT INTO terms (name, start_day, end_day, created_at)
SELECT 'Semester 1', to_char((now() AT TIME ZONE 'Asia/Phnom_Penh')::date - 60, 'YYYY-MM-DD'),
       to_char((now() AT TIME ZONE 'Asia/Phnom_Penh')::date + 90, 'YYYY-MM-DD'), '2026-01-01T00:00:00';

-- 4d) Bora (IT, Year 2) repeats BA101, a Year 1 Business subject
INSERT INTO subject_students (subject_id, student_id, mode)
SELECT s.id, st.id, 'add' FROM subjects s, students st WHERE s.code = 'BA101' AND st.student_code = 'IT24001';

-- 5) Timetable: the same classes every day of the week, so you can test on any day.
--    created_at = now, so classes that already started today don't send a summary.
INSERT INTO timetable (subject_id, weekday, start_time, end_time, room, created_at)
SELECT s.id, d, v.start_time, v.end_time, v.room,
       to_char(now() AT TIME ZONE 'Asia/Phnom_Penh', 'YYYY-MM-DD"T"HH24:MI:SS')
FROM (VALUES ('IT201', '07:30', '09:00', 'R201'),
             ('BA101', '08:00', '09:30', 'R105'),
             ('SE202', '09:15', '10:45', 'R202'),
             ('NE203', '09:15', '10:45', 'R301'),
             ('IT201', '14:00', '15:30', 'R201'),
             ('BA101', '14:00', '15:30', 'R105')) AS v(code, start_time, end_time, room)
JOIN subjects s ON s.code = v.code
CROSS JOIN generate_series(0, 6) AS d;

-- 6) A class that is on RIGHT NOW in room LAB1 (started 5 min ago, ends in 40 min),
--    so you can test a classroom reader immediately. Tap within 5 min = on time, later = late.
--    When it ends, the class summary image goes to Telegram.
INSERT INTO timetable (subject_id, weekday, start_time, end_time, room, created_at)
SELECT s.id,
       extract(isodow FROM now() AT TIME ZONE 'Asia/Phnom_Penh')::int - 1,
       to_char(now() AT TIME ZONE 'Asia/Phnom_Penh' - interval '5 minutes', 'HH24:MI'),
       to_char(now() AT TIME ZONE 'Asia/Phnom_Penh' + interval '40 minutes', 'HH24:MI'),
       'LAB1',
       to_char(now() AT TIME ZONE 'Asia/Phnom_Penh' - interval '1 day', 'YYYY-MM-DD"T"HH24:MI:SS')
FROM subjects s WHERE s.code = 'IT201';   -- all IT Year 2 students (SE, NE, IT)

-- 7) Gate history for the last 6 days (History page, trend chart, student calendar).
--    Bora is always late; Piseth and Makara miss every second day.
--    Vanna leaves at 13:1x every third day, before her last class (IT201 until 15:30)
--    ends -> "Left early". Everyone else checks out at 16:3x, after their classes.
INSERT INTO attendance (student_id, day, check_in, check_out, status, left_early)
SELECT st.id, to_char((now() AT TIME ZONE 'Asia/Phnom_Penh')::date - n, 'YYYY-MM-DD'),
       CASE WHEN st.student_code = 'IT24001' THEN '07:4' || (n % 10) || ':00'
            ELSE '07:0' || ((st.id + n) % 10) || ':00' END,
       CASE WHEN st.student_code = 'NE24002' AND n % 3 = 0 THEN '13:1' || (n % 10) || ':00'
            ELSE '16:3' || (n % 10) || ':00' END,
       CASE WHEN st.student_code = 'IT24001' THEN 'Late' ELSE 'Present' END,
       CASE WHEN st.student_code = 'NE24002' AND n % 3 = 0 THEN '15:30' END
FROM students st CROSS JOIN generate_series(1, 6) AS n
WHERE NOT (st.student_code IN ('SE24002', 'MK25001') AND n % 2 = 0);

-- 8) Class history for the last 6 days (morning IT201 and BA101).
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
JOIN students st ON st.year = sj.year AND (
       EXISTS (SELECT 1 FROM majors m WHERE LOWER(m.name) = LOWER(st.major) AND m.department_id = sj.department_id)
       OR '|' || LOWER(sj.majors) || '|' LIKE '%|' || LOWER(st.major) || '|%')
CROSS JOIN LATERAL (SELECT CASE
    WHEN st.student_code IN ('SE24002', 'MK25001') AND dy.n % 2 = 0 THEN 'Absent'
    WHEN st.student_code = 'IT24001' THEN 'Late'
    ELSE 'Present' END AS status) x;

-- 8b) Sreyneang was sick 3 days ago: leave -> that class is Excused (doesn't count against her)
INSERT INTO leaves (student_id, first_day, last_day, reason, created_by, created_at)
SELECT id, to_char((now() AT TIME ZONE 'Asia/Phnom_Penh')::date - 3, 'YYYY-MM-DD'),
       to_char((now() AT TIME ZONE 'Asia/Phnom_Penh')::date - 3, 'YYYY-MM-DD'), 'Sick (doctor''s letter)', 'admin',
       '2026-01-01T00:00:00'
FROM students WHERE student_code = 'SE24003';
UPDATE class_attendance SET status = 'Excused', time = NULL, note = 'Sick (doctor''s letter)'
WHERE student_id = (SELECT id FROM students WHERE student_code = 'SE24003')
  AND day = to_char((now() AT TIME ZONE 'Asia/Phnom_Penh')::date - 3, 'YYYY-MM-DD');

INSERT INTO class_closed (timetable_id, day, closed_at)
SELECT DISTINCT timetable_id, day, day || 'T23:00:00' FROM class_attendance;

-- Check: should show 2 departments, 10 students, 4 subjects, 43 classes a week, 60 class records, 1 term,
--        2 early check-outs
SELECT (SELECT COUNT(*) FROM departments) AS departments,
       (SELECT COUNT(*) FROM students) AS students,
       (SELECT COUNT(*) FROM subjects) AS subjects,
       (SELECT COUNT(*) FROM timetable) AS classes_a_week,
       (SELECT COUNT(*) FROM class_attendance) AS class_records,
       (SELECT COUNT(*) FROM terms) AS terms,
       (SELECT COUNT(*) FROM attendance WHERE left_early IS NOT NULL) AS left_early;
