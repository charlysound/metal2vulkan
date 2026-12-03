//! Offline mesh pipeline consumer for a bounded release-build measurement.
use metal2vulkan::device::{Device, DeviceDescription, DevicePolicy};
use metal2vulkan::library::Library;
use metal2vulkan::pipeline::{FunctionDescriptor, MeshPipelineDescriptor, StageSource};
use metal2vulkan::Budget;
use std::{error::Error, fs, path::Path, process::Command, time::Instant};

fn main() -> Result<(), Box<dyn Error>> {
    let began = Instant::now();
    let args: Vec<_> = std::env::args().skip(1).collect();
    if args.len() != 5 {
        return Err("expected AIR, profile JSON, object entry or -, mesh entry, scratch directory".into());
    }
    let description = DeviceDescription::from_khronos_json(&fs::read_to_string(&args[1])?, None)?;
    let device = Device::from_queries(description, DevicePolicy::default())?;
    let library = Library::from_air(&fs::read(&args[0])?)?;
    let mut descriptor = MeshPipelineDescriptor::new(StageSource::Function(
        FunctionDescriptor::new(library.function(&args[3])?),
    ));
    descriptor.rasterization_enabled = false;
    if args[2] != "-" {
        descriptor.object = Some(StageSource::Function(FunctionDescriptor::new(
            library.function(&args[2])?,
        )));
    }
    let pipeline = device.compile_mesh_pipeline(&descriptor, &Budget::standard())?;
    let validator = std::env::var_os("METAL2VULKAN_SPIRV_VAL").unwrap_or("spirv-val".into());
    for (index, stage) in pipeline.stages.iter().enumerate() {
        let output = Path::new(&args[4]).join(format!("stage-{index}.spv"));
        let bytes: Vec<_> = stage.spirv.iter().flat_map(|word| word.to_le_bytes()).collect();
        fs::write(&output, bytes)?;
        let checked = Command::new(&validator)
            .args(["--target-env", "vulkan1.3"])
            .arg(&output)
            .output()?;
        if !checked.status.success() {
            return Err(format!("SPIR-V validation: {}", String::from_utf8_lossy(&checked.stderr)).into());
        }
        fs::remove_file(output)?;
    }
    let elapsed = began.elapsed().as_secs_f64();
    if elapsed > 20.0 {
        return Err("translation, validation and reporting exceeded 20 seconds".into());
    }
    println!("{{\"elapsed_seconds\":{elapsed},\"stages\":{}}}", pipeline.stages.len());
    Ok(())
}
