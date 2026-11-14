-- Migration to extend academic_events table with new fields
-- Run this against the database

-- Add new columns to academic_events
ALTER TABLE schoolers.academic_events 
ADD COLUMN IF NOT EXISTS description TEXT,
ADD COLUMN IF NOT EXISTS applicable_class_ids INTEGER[] DEFAULT '{}',
ADD COLUMN IF NOT EXISTS subject_ids INTEGER[] DEFAULT '{}';

-- Create indexes for the array columns (for faster filtering)
CREATE INDEX IF NOT EXISTS idx_academic_events_applicable_classes 
ON schoolers.academic_events USING GIN (applicable_class_ids);

CREATE INDEX IF NOT EXISTS idx_academic_events_subjects 
ON schoolers.academic_events USING GIN (subject_ids);

-- Update the event_type check constraint to include all types from mockup
-- (exam_period, revision, result_date, other are already there)
-- Holidays are separate from academic_events, so we don't add 'holiday' here