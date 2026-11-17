import json
import subprocess
import os

highlights_file = "downloads/highlights.json"
input_dir = "downloads/clips"
output_dir = "downloads/clips_with_captions"
os.makedirs(output_dir, exist_ok=True)

# હાઇલાઇટ્સ વાંચો
with open(highlights_file, "r", encoding="utf-8") as f:
    highlights = json.load(f)

for i, clip in enumerate(highlights, 1):
    input_path = os.path.join(input_dir, f"clip_{i}.mp4")
    output_path = os.path.join(output_dir, f"clip_{i}_captioned.mp4")
    
    if not os.path.exists(input_path):
        continue
        
    caption_text = clip.get("text", "Highlight")
    # FFmpeg માટે ટેક્સ્ટમાં સ્પેશિયલ કેરેક્ટર્સ કે કોમા એસ્કેપ કરવા પડે
    safe_text = caption_text.replace("'", "").replace(":", " -")[:60] # લાંબુ લખાણ હોય તો શોર્ટ કરી શકાય
    
    # FFmpeg drawtext ફિલ્ટર (ફૉન્ટ સાઈઝ, કલર, અને બેકગ્રાઉન્ડ બોક્સ સાથે)
    # નોંધ: fontfile માં તમે તમારા કમ્પ્યુટરનો કોઈ સુંદર ફૉન્ટ (.ttf) આપી શકો છો
    drawtext_filter = (
        f"drawtext=text='{safe_text}':"
        f"fontcolor=white:fontsize=24:box=1:boxcolor=black@0.6:"
        f"boxborderw=10:x=(w-text_w)/2:y=h-th-50"
    )
    
    cmd = [
        "ffmpeg",
        "-y",
        "-i", input_path,
        "-vf", drawtext_filter,
        "-c:v", "libx264",
        "-c:a", "copy",
        output_path
    ]
    
    print(f"Adding captions to Clip {i}...")
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    
    if result.returncode == 0:
        print(f"Successfully saved captioned clip: {output_path}")
    else:
        print(f"Error on clip {i}: {result.stderr.decode('utf-8')}")

print("\nAll captioned clips generated successfully!")