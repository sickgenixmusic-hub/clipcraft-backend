import json
import subprocess
import os

# ડાઉનલોડ કરેલો ઓરિજિનલ વિડિયો અને હાઇલાઇટ્સ ફાઈલનો પાથ
video_path = "downloads/Z9tZzzwqY-A.webm" # અથવા તમારી વીડિયો ફાઈલનું નામ
highlights_file = "downloads/highlights.json"

# આઉટપુટ ક્લિપ્સ સેવ કરવા માટેનું ફોલ્ડર
output_dir = "downloads/clips"
os.makedirs(output_dir, exist_ok=True)

# હાઇલાઇટ્સ વાંચો
with open(highlights_file, "r", encoding="utf-8") as f:
    highlights = json.load(f)

print(f"Total Highlights to process: {len(highlights)}")

for i, clip in enumerate(highlights, 1):
    start_time = clip["start"]
    end_time = clip["end"]
    duration = end_time - start_time
    
    output_path = os.path.join(output_dir, f"clip_{i}.mp4")
    
    # FFmpeg કમાન્ડ: સ્ટાર્ટ ટાઈમથી ડ્યુરેશન જેટલો વિડિયો કટ કરવા માટે
    # (અહીં આપણે વીડિયો અને ઓડિયો પર બેઝિક ફિલ્ટર અથવા સ્મૂથ કટિંગ કરી શકીએ છીએ)
    cmd = [
        "ffmpeg",
        "-y",
        "-ss", str(start_time),
        "-i", video_path,
        "-t", str(duration),
        "-c:v", "libx264",
        "-c:a", "aac",
        output_path
    ]
    
    print(f"Processing Clip {i} (Start: {start_time}s, End: {end_time}s)...")
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    
    if result.returncode == 0:
        print(f"Successfully saved: {output_path}")
    else:
        print(f"Error processing clip {i}: {result.stderr.decode('utf-8')}")

print("\nAll highlight clips generated successfully!")